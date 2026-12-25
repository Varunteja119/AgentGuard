import hashlib
import json
import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import create_db_engine
from app.main import create_app
from app.models import (
    ActionLedger,
    Actor,
    Approval,
    AuditLog,
    Base,
    Order,
    PolicyVersion,
    Refund,
    Tenant,
)
from app.schemas.actions import Action
from app.schemas.policies import PolicyConfig
from app.services.policies import publish_policy
from app.services.postgres import Identity, submit_action


@pytest.fixture
def sessions():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        Base.metadata.create_all(conn)
    try:
        yield sessionmaker(engine)
    finally:
        engine.dispose()


def policy_config(version=1, limit=10000, roles=None):
    return PolicyConfig.model_validate(
        {
            "version": version,
            "currency": "AED",
            "refund": {
                "allowed_roles": ["support"] if roles is None else roles,
                "automatic_cumulative_limit": limit,
                "require_approval_above_limit": True,
            },
        }
    )


def setup_shop(factory, limit=10000, *, with_policy=True):
    tenant = uuid4()
    people = [Identity(tenant, uuid4()) for _ in range(4)]
    with factory.begin() as db:
        db.add(Tenant(tenant_id=tenant, name="Test"))
        db.flush()
        for person, role in zip(
            people, ["support", "support", "guest", "policy_admin"], strict=True
        ):
            db.add(
                Actor(
                    tenant_id=tenant,
                    actor_id=person.actor_id,
                    name="test",
                    actor_type="human",
                    role=role,
                )
            )
        db.add(Order(tenant_id=tenant, order_id="A", currency="AED", paid_amount=30000))
        db.flush()
        if with_policy:
            publish_policy(db, people[-1], policy_config(limit=limit))
    return people


def exercise(factory):
    first, second, guest, _ = setup_shop(factory)
    other = setup_shop(factory)[0]

    def send(who, key, amount):
        return submit_action(
            factory, who, key, Action(tool="refund", order="A", amount=amount)
        ).decision

    assert send(first, "1", 8000) == "allow"
    assert send(second, "1", 8000) == "deny"
    assert send(guest, "1", 8000) == "deny"
    assert send(second, "1", 100) == "deny"
    assert send(second, "2", 2001) == "review"
    assert send(first, "2", 2001) == "deny"
    assert send(first, "3", 22001) == "deny"
    assert send(other, "1", 8000) == "allow"
    with factory.begin() as db:

        def rows(model):
            return db.scalars(
                select(model).where(model.tenant_id == first.tenant_id)
            ).all()

        assert [r.amount for r in rows(Refund)] == [8000]
        (approval,) = rows(Approval)
        assert approval.requested_by == second.actor_id and approval.status == "pending"
        assert approval.expires_at > approval.created_at
        assert len(rows(ActionLedger)) == 3
        assert len([a for a in rows(AuditLog) if a.request_id is not None]) == 7
        (policy,) = rows(PolicyVersion)
        assert all(
            row.policy_version_id == policy.policy_version_id
            for row in rows(ActionLedger)
        )


def test_gateway(sessions):
    exercise(sessions)


def test_api_and_rollback(sessions):
    who = setup_shop(sessions)[0]

    def fail(*args):
        raise RuntimeError("audit unavailable")

    event.listen(AuditLog, "before_insert", fail)
    try:
        with pytest.raises(RuntimeError, match="audit unavailable"):
            submit_action(
                sessions, who, "1", Action(tool="refund", order="A", amount=5000)
            )
    finally:
        event.remove(AuditLog, "before_insert", fail)
    with sessions.begin() as db:
        assert db.scalar(select(Refund)) is None
        assert db.scalar(select(ActionLedger)) is None
    with TestClient(
        create_app(sessions=sessions, auth_required=False, identity=who)
    ) as client:

        def send():
            return client.post(
                "/v1/actions",
                headers={"Idempotency-Key": "1"},
                json={"tool": "refund", "order": "A", "amount": 5000},
            ).json()

        assert send()["decision"] == "allow"
        with sessions.begin() as db:
            db.get(Actor, (who.tenant_id, who.actor_id)).is_active = False
        assert send()["decision"] == "deny"


def exercise_policy_changes(factory):
    first, _, guest, admin = setup_shop(factory, limit=10000)
    other = setup_shop(factory, limit=3000)[0]
    action = Action(tool="refund", order="A", amount=8000)
    assert submit_action(factory, first, "original", action).decision == "allow"
    assert submit_action(factory, other, "original", action).decision == "review"
    with factory.begin() as db:
        v1 = db.get(ActionLedger, (first.tenant_id, "original")).policy_version_id
        v2 = publish_policy(db, admin, policy_config(2, 5000)).policy_version_id
    assert submit_action(factory, first, "original", action).decision == "replay"
    small = Action(tool="refund", order="A", amount=100)
    assert submit_action(factory, first, "new", small).decision == "review"
    with factory.begin() as db:
        v3 = publish_policy(
            db, admin, policy_config(3, 10000, ["guest", "policy_admin"])
        ).policy_version_id
    assert submit_action(factory, first, "original", action).reason == "role"
    assert submit_action(factory, guest, "guest", small).decision == "allow"
    assert submit_action(factory, admin, "admin", small).reason == "role"
    with factory.begin() as db:
        assert (
            db.get(ActionLedger, (first.tenant_id, "original")).policy_version_id == v1
        )
        assert db.get(ActionLedger, (first.tenant_id, "new")).policy_version_id == v2
        assert db.get(ActionLedger, (first.tenant_id, "guest")).policy_version_id == v3
        audit = db.scalars(
            select(AuditLog).where(
                AuditLog.tenant_id == first.tenant_id, AuditLog.request_id == "original"
            )
        ).all()
        retry = next(row for row in audit if row.event_type == "retry")
        assert retry.policy_version_id == v1
        assert retry.event_metadata["authorization_policy_version_id"] == str(v2)
        denied = next(row for row in audit if row.event_type == "unauthorized")
        assert denied.policy_version_id == v3
        refunds = db.scalars(
            select(Refund).where(Refund.tenant_id == first.tenant_id)
        ).all()
        assert sorted(row.amount for row in refunds) == [100, 8000]


def test_policy_changes_and_retry(sessions):
    exercise_policy_changes(sessions)


@pytest.mark.parametrize("corrupt", [False, True])
def test_unavailable_policy_denies(sessions, corrupt):
    who, _, _, admin = setup_shop(sessions, with_policy=corrupt)
    bad_version = None
    if corrupt:
        with sessions.begin() as db:
            row = PolicyVersion(
                tenant_id=who.tenant_id,
                created_by=admin.actor_id,
                version=2,
                configuration={},
                activated_at=datetime.now(UTC),
            )
            db.add(row)
            db.flush()
            bad_version = row.policy_version_id
    action = Action(tool="refund", order="A", amount=5000)
    result = submit_action(sessions, who, "denied", action)
    assert result.decision == "deny"
    assert result.reason == ("invalid policy" if corrupt else "policy unavailable")
    with sessions.begin() as db:
        ledger = db.get(ActionLedger, (who.tenant_id, "denied"))
        assert (
            ledger.policy_version_id == bad_version
            and ledger.execution_status == "not_executed"
        )
        audit = db.scalar(select(AuditLog).where(AuditLog.request_id == "denied"))
        assert audit.policy_version_id == bad_version
        assert audit.event_type == "policy_unavailable"
        assert db.scalar(select(Refund)) is None
        assert db.scalar(select(Approval)) is None


@pytest.mark.parametrize("amount", [True, 1.0, "1", 0, 2**63])
def test_mutated_action_cannot_replay(sessions, amount):
    who = setup_shop(sessions)[0]
    action = Action(tool="refund", order="A", amount=1)
    assert submit_action(sessions, who, "one", action).decision == "allow"
    action.amount = amount
    assert submit_action(sessions, who, "one", action).reason == "invalid action"
    with sessions() as db:
        assert len(db.scalars(select(Refund)).all()) == 1
        assert len(db.scalars(select(ActionLedger)).all()) == 1


@pytest.mark.parametrize("key", ["", "a" * 129, "bad key", "key\x00", "key\n"])
def test_invalid_direct_request_id(sessions, key):
    who = setup_shop(sessions)[0]
    action = Action(tool="refund", order="A", amount=1)
    assert submit_action(sessions, who, key, action).reason == "invalid request ID"
    with sessions() as db:
        assert db.scalar(select(ActionLedger)) is None
        assert db.scalar(select(Refund)) is None


def test_cross_tenant_order_denied(sessions):
    shop = setup_shop(sessions)[0]
    other = setup_shop(sessions)[0]
    with sessions.begin() as db:
        db.add(
            Order(
                tenant_id=other.tenant_id,
                order_id="private",
                currency="AED",
                paid_amount=10000,
            )
        )
    action = Action(tool="refund", order="private", amount=100)
    assert submit_action(sessions, shop, "same", action).reason == "order unavailable"
    assert submit_action(sessions, other, "same", action).decision == "allow"
    with sessions() as db:
        (refund,) = db.scalars(select(Refund)).all()
        assert refund.tenant_id == other.tenant_id


def test_denied_request_stays_denied_after_policy_publication(sessions):
    who, _, _, admin = setup_shop(sessions, with_policy=False)
    action = Action(tool="refund", order="A", amount=100)
    assert submit_action(sessions, who, "original", action).decision == "deny"
    with sessions.begin() as db:
        active = publish_policy(db, admin, policy_config()).policy_version_id
    assert (
        submit_action(sessions, who, "original", action).reason
        == "deny policy unavailable"
    )
    with sessions() as db:
        assert db.scalar(select(Refund)) is None
        audit = db.scalar(select(AuditLog).where(AuditLog.event_type == "retry"))
        assert audit.policy_version_id is None
        assert audit.event_metadata["authorization_policy_version_id"] == str(active)
    assert submit_action(sessions, who, "new", action).decision == "allow"


def test_legacy_ledger_retry(sessions):
    who = setup_shop(sessions)[0]
    action = Action(tool="refund", order="A", amount=100)
    payload = action.model_dump()
    with sessions.begin() as db:
        db.add(
            ActionLedger(
                tenant_id=who.tenant_id,
                actor_id=who.actor_id,
                request_id="legacy",
                tool_name=action.tool,
                payload=payload,
                payload_hash=hashlib.sha256(
                    json.dumps(payload, sort_keys=True).encode()
                ).hexdigest(),
                decision="allow",
                reason="within limit",
                execution_status="succeeded",
            )
        )
        db.flush()
        db.add(
            Refund(
                tenant_id=who.tenant_id, request_id="legacy", order_id="A", amount=100
            )
        )
    result = submit_action(sessions, who, "legacy", action)
    assert result.decision == "replay"
    with sessions() as db:
        assert len(db.scalars(select(Refund)).all()) == 1
        retry = db.scalar(select(AuditLog).where(AuditLog.event_type == "retry"))
        assert retry.policy_version_id is None
        assert retry.event_metadata["authorization_policy_version_id"]


def test_corrupt_payload_hash_blocks_replay(sessions):
    who = setup_shop(sessions)[0]
    action = Action(tool="refund", order="A", amount=100)
    assert submit_action(sessions, who, "one", action).decision == "allow"
    with sessions.begin() as db:
        db.get(ActionLedger, (who.tenant_id, "one")).payload_hash = "corrupt"
    assert submit_action(sessions, who, "one", action).reason == "request ID conflict"
    with sessions() as db:
        assert len(db.scalars(select(Refund)).all()) == 1


def test_review_rolls_back_when_audit_fails(sessions):
    who = setup_shop(sessions)[0]
    action = Action(tool="refund", order="A", amount=10001)

    def fail(*args):
        raise RuntimeError("audit unavailable")

    event.listen(AuditLog, "before_insert", fail)
    try:
        with pytest.raises(RuntimeError, match="audit unavailable"):
            submit_action(sessions, who, "review", action)
    finally:
        event.remove(AuditLog, "before_insert", fail)
    with sessions() as db:
        assert db.scalar(select(Approval)) is None
        assert db.scalar(select(ActionLedger)) is None
    assert submit_action(sessions, who, "review", action).decision == "review"
    assert submit_action(sessions, who, "review", action).decision == "replay"
    with sessions() as db:
        assert len(db.scalars(select(Approval)).all()) == 1
        assert db.scalar(select(Refund)) is None


@pytest.mark.skipif(
    os.getenv("AGENTGUARD_TEST_POSTGRES") != "1", reason="requires migrated PostgreSQL"
)
def test_live_gateway():
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            outer = conn.begin()
            try:
                factory = sessionmaker(conn, join_transaction_mode="create_savepoint")
                exercise(factory)
                exercise_policy_changes(factory)
            finally:
                outer.rollback()
    finally:
        engine.dispose()
