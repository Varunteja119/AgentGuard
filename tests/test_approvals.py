import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from test_gateway import policy_config, setup_shop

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
from app.review_approvals import build_parser, execute
from app.schemas.actions import Action
from app.services import approvals as approval_service
from app.services.approvals import (
    ApprovalError,
    approve_approval,
    cancel_approval,
    expire_approval,
    list_pending_approvals,
    list_requested_approvals,
    reject_approval,
)
from app.services.policies import publish_policy
from app.services.postgres import Identity, payload_digest, submit_action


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


def add_reviewer(factory, tenant, *, role="approver", actor_type="human", active=True):
    who = Identity(tenant, uuid4())
    with factory.begin() as db:
        db.add(
            Actor(
                tenant_id=tenant,
                actor_id=who.actor_id,
                name="Reviewer",
                role=role,
                actor_type=actor_type,
                is_active=active,
            )
        )
    return who


def setup_review(factory):
    requester, _, _, admin = setup_shop(factory)
    reviewer = add_reviewer(factory, requester.tenant_id)
    assert (
        submit_action(
            factory, requester, "review", Action(tool="refund", order="A", amount=15000)
        ).decision
        == "review"
    )
    with factory() as db:
        approval = db.scalar(
            select(Approval).where(Approval.tenant_id == requester.tenant_id)
        )
        return requester, reviewer, admin, approval.approval_id


def age_approval(factory, approval_id):
    with factory.begin() as db:
        approval = db.get(Approval, approval_id)
        approval.created_at = datetime.now(UTC) - timedelta(hours=25)
        approval.expires_at = datetime.now(UTC) - timedelta(hours=1)


def exercise_expiry(factory):
    requester, reviewer, _, approval_id = setup_review(factory)
    (pending,) = list_pending_approvals(factory, reviewer)
    assert pending.approval_id == approval_id
    assert pending.requested_by == requester.actor_id
    assert pending.payload == {"tool": "refund", "order": "A", "amount": 15000}
    assert pending.policy_version_id is not None
    assert pending.expires_at.tzinfo == UTC
    with pytest.raises(ApprovalError, match="has not expired"):
        expire_approval(factory, reviewer, approval_id)
    age_approval(factory, approval_id)
    assert list_pending_approvals(factory, reviewer) == []
    assert expire_approval(factory, reviewer, approval_id) == "expired"
    assert expire_approval(factory, reviewer, approval_id) == "expired"
    with factory() as db:
        approval = db.get(Approval, approval_id)
        assert approval.status == "expired" and approval.reviewed_by is None
        ledger = db.get(ActionLedger, (requester.tenant_id, "review"))
        assert (ledger.decision, ledger.execution_status) == ("review", "not_executed")
        (audit,) = db.scalars(
            select(AuditLog).where(
                AuditLog.tenant_id == requester.tenant_id,
                AuditLog.event_type == "approval_expired",
            )
        ).all()
        assert audit.actor_id == reviewer.actor_id
        assert audit.policy_version_id == ledger.policy_version_id
        assert audit.event_metadata["previous_status"] == "pending"
        assert (
            db.scalar(select(Refund).where(Refund.tenant_id == requester.tenant_id))
            is None
        )

    replay = submit_action(
        factory, requester, "review", Action(tool="refund", order="A", amount=15000)
    )
    assert (replay.approval_status, replay.execution_status) == (
        "expired",
        "not_executed",
    )


def test_expiry(sessions):
    exercise_expiry(sessions)


@pytest.mark.parametrize(
    "role,actor_type,active",
    [
        ("support", "human", True),
        ("policy_admin", "human", True),
        ("approver", "agent", True),
        ("approver", "service", True),
        ("approver", "human", False),
    ],
)
def test_unauthorized_reviewers(sessions, role, actor_type, active):
    requester, _, _, approval_id = setup_review(sessions)
    actor = add_reviewer(
        sessions, requester.tenant_id, role=role, actor_type=actor_type, active=active
    )
    age_approval(sessions, approval_id)
    with pytest.raises(ApprovalError, match="review unauthorized"):
        list_pending_approvals(sessions, actor)
    with pytest.raises(ApprovalError, match="review unauthorized"):
        expire_approval(sessions, actor, approval_id)
    with sessions() as db:
        assert db.get(Approval, approval_id).status == "pending"


def test_tenant_scope_and_missing_identity(sessions):
    requester, reviewer, _, approval_id = setup_review(sessions)
    _, other, _, other_id = setup_review(sessions)
    assert [row.approval_id for row in list_pending_approvals(sessions, reviewer)] == [
        approval_id
    ]
    assert [row.approval_id for row in list_pending_approvals(sessions, other)] == [
        other_id
    ]
    with pytest.raises(ApprovalError, match="approval unavailable"):
        expire_approval(sessions, other, approval_id)
    with pytest.raises(ApprovalError, match="review unauthorized"):
        list_pending_approvals(sessions, Identity(requester.tenant_id, uuid4()))
    with sessions.begin() as db:
        db.get(Tenant, requester.tenant_id).is_active = False
    with pytest.raises(ApprovalError, match="review unauthorized"):
        expire_approval(sessions, reviewer, approval_id)


def test_no_self_review_even_after_role_change(sessions):
    requester, _, _, approval_id = setup_review(sessions)
    with sessions.begin() as db:
        db.get(Actor, (requester.tenant_id, requester.actor_id)).role = "approver"
    assert list_pending_approvals(sessions, requester) == []
    with pytest.raises(ApprovalError, match="approval unavailable"):
        expire_approval(sessions, requester, approval_id)


def test_approver_cannot_request_refund(sessions):
    _, reviewer, admin, _ = setup_review(sessions)
    with sessions.begin() as db:
        publish_policy(
            db, admin, policy_config(version=2, roles=["support", "approver"])
        )
    assert (
        submit_action(
            sessions, reviewer, "new", Action(tool="refund", order="A", amount=100)
        ).reason
        == "role"
    )


def test_inconsistent_ledger_blocks_transition(sessions):
    requester, reviewer, _, approval_id = setup_review(sessions)
    age_approval(sessions, approval_id)
    with sessions.begin() as db:
        db.get(
            ActionLedger, (requester.tenant_id, "review")
        ).execution_status = "succeeded"
    with pytest.raises(ApprovalError, match="invalid approval state"):
        expire_approval(sessions, reviewer, approval_id)


def test_expiry_rollback(sessions):
    requester, reviewer, _, approval_id = setup_review(sessions)
    age_approval(sessions, approval_id)

    def fail(*args):
        raise RuntimeError("audit unavailable")

    event.listen(AuditLog, "before_insert", fail)
    try:
        with pytest.raises(RuntimeError, match="audit unavailable"):
            expire_approval(sessions, reviewer, approval_id)
    finally:
        event.remove(AuditLog, "before_insert", fail)
    with sessions() as db:
        assert db.get(Approval, approval_id).status == "pending"
        assert (
            db.get(ActionLedger, (requester.tenant_id, "review")).execution_status
            == "pending"
        )
    assert expire_approval(sessions, reviewer, approval_id) == "expired"


def fingerprint(factory, requester, request_id="review"):
    with factory() as db:
        return db.get(ActionLedger, (requester.tenant_id, request_id)).payload_hash


def exercise_approval(factory):
    requester, reviewer, admin, approval_id = setup_review(factory)
    (pending,) = list_pending_approvals(factory, reviewer)
    original_policy = pending.policy_version_id
    with factory.begin() as db:
        current_policy = publish_policy(
            db, admin, policy_config(version=2, limit=5000)
        ).policy_version_id
    result = approve_approval(
        factory,
        reviewer,
        approval_id,
        expected_payload_hash=pending.payload_hash,
        comments="Verified",
    )
    assert (result.status, result.execution_status, result.replayed) == (
        "approved",
        "succeeded",
        False,
    )
    replay = approve_approval(
        factory, reviewer, approval_id, expected_payload_hash=pending.payload_hash
    )
    assert replay.status == "approved" and replay.replayed
    with factory() as db:
        approval = db.get(Approval, approval_id)
        assert (
            approval.reviewed_by == reviewer.actor_id
            and approval.comments == "Verified"
        )
        assert approval.reviewed_at is not None
        ledger = db.get(ActionLedger, (requester.tenant_id, "review"))
        assert (ledger.decision, ledger.execution_status) == ("review", "succeeded")
        assert ledger.policy_version_id == original_policy
        (refund,) = db.scalars(
            select(Refund).where(Refund.tenant_id == requester.tenant_id)
        ).all()
        assert (refund.request_id, refund.order_id, refund.amount) == (
            "review",
            "A",
            15000,
        )
        (audit,) = db.scalars(
            select(AuditLog).where(
                AuditLog.tenant_id == requester.tenant_id,
                AuditLog.event_type == "approval_executed",
            )
        ).all()
        assert audit.actor_id == reviewer.actor_id
        assert audit.policy_version_id == current_policy
        assert audit.event_metadata["original_policy_version_id"] == str(
            original_policy
        )
        assert audit.event_metadata["requested_by"] == str(requester.actor_id)
        assert audit.event_metadata["comments"] == "Verified"
        assert audit.event_metadata["requester_role"] == "support"
    assert list_pending_approvals(factory, reviewer) == []
    action = Action(tool="refund", order="A", amount=15000)
    replay = submit_action(factory, requester, "review", action)
    assert (replay.decision, replay.approval_status, replay.execution_status) == (
        "replay",
        "approved",
        "succeeded",
    )


def test_approve_and_replay(sessions):
    exercise_approval(sessions)


def test_approval_still_required_after_limit_increases(sessions):
    requester, reviewer, admin, approval_id = setup_review(sessions)
    with sessions.begin() as db:
        publish_policy(db, admin, policy_config(version=2, limit=30000))
    assert (
        approve_approval(
            sessions,
            reviewer,
            approval_id,
            expected_payload_hash=fingerprint(sessions, requester),
        ).status
        == "approved"
    )


def test_approval_rechecks_remaining_balance(sessions):
    requester, reviewer, _, first_id = setup_review(sessions)
    assert (
        submit_action(
            sessions,
            requester,
            "second",
            Action(tool="refund", order="A", amount=20000),
        ).decision
        == "review"
    )
    second = next(
        row
        for row in list_pending_approvals(sessions, reviewer)
        if row.request_id == "second"
    )
    assert (
        approve_approval(
            sessions,
            reviewer,
            second.approval_id,
            expected_payload_hash=second.payload_hash,
        ).status
        == "approved"
    )
    result = approve_approval(
        sessions,
        reviewer,
        first_id,
        expected_payload_hash=fingerprint(sessions, requester),
    )
    assert (result.status, result.execution_status, result.reason) == (
        "pending",
        "pending",
        "exceeds payment",
    )
    with sessions() as db:
        assert [refund.amount for refund in db.scalars(select(Refund)).all()] == [20000]
        assert db.get(Approval, first_id).reviewed_by is None
        audit = db.scalar(
            select(AuditLog).where(AuditLog.event_type == "approval_blocked")
        )
        assert audit.reason == "exceeds payment"


@pytest.mark.parametrize(
    "change,reason",
    [
        ("inactive", "identity unavailable"),
        ("role", "role"),
        ("policy", "role"),
        ("currency", "unsupported currency"),
    ],
)
def test_approval_rechecks_current_authorization(sessions, change, reason):
    requester, reviewer, admin, approval_id = setup_review(sessions)
    with sessions.begin() as db:
        if change == "policy":
            publish_policy(db, admin, policy_config(version=2, roles=["guest"]))
        elif change == "currency":
            db.get(Order, (requester.tenant_id, "A")).currency = "USD"
        else:
            actor = db.get(Actor, (requester.tenant_id, requester.actor_id))
            if change == "inactive":
                actor.is_active = False
            else:
                actor.role = "guest"
    result = approve_approval(
        sessions,
        reviewer,
        approval_id,
        expected_payload_hash=fingerprint(sessions, requester),
    )
    assert (result.status, result.reason) == ("pending", reason)
    with sessions() as db:
        assert db.scalar(select(Refund)) is None
        assert db.get(Approval, approval_id).status == "pending"


@pytest.mark.parametrize(
    "tamper", ["payload", "payload_hash", "both", "tool", "invalid_amount"]
)
def test_approval_binds_original_payload(sessions, tamper):
    requester, reviewer, _, approval_id = setup_review(sessions)
    digest = fingerprint(sessions, requester)
    with sessions.begin() as db:
        ledger = db.get(ActionLedger, (requester.tenant_id, "review"))
        if tamper in ("payload", "both"):
            ledger.payload = {**ledger.payload, "amount": 15001}
        if tamper == "both":
            ledger.payload_hash = payload_digest(ledger.payload)
        if tamper == "payload_hash":
            ledger.payload_hash = "bad"
        if tamper == "tool":
            ledger.tool_name = "transfer"
        if tamper == "invalid_amount":
            ledger.payload = {**ledger.payload, "amount": True}
            ledger.payload_hash = payload_digest(ledger.payload)
            digest = ledger.payload_hash
    with pytest.raises(
        ApprovalError, match="invalid original action|approval payload changed"
    ):
        approve_approval(sessions, reviewer, approval_id, expected_payload_hash=digest)
    with sessions() as db:
        assert db.scalar(select(Refund)) is None
        assert db.get(Approval, approval_id).status == "pending"


def test_approval_attempt_expires_overdue_request(sessions):
    requester, reviewer, _, approval_id = setup_review(sessions)
    age_approval(sessions, approval_id)
    digest = fingerprint(sessions, requester)
    result = approve_approval(
        sessions, reviewer, approval_id, expected_payload_hash=digest
    )
    assert (result.status, result.execution_status) == ("expired", "not_executed")
    assert approve_approval(
        sessions, reviewer, approval_id, expected_payload_hash=digest
    ).replayed
    with sessions() as db:
        assert db.scalar(select(Refund)) is None


def test_deadline_rechecked_after_balance_check(sessions, monkeypatch):
    requester, reviewer, _, approval_id = setup_review(sessions)
    (pending,) = list_pending_approvals(sessions, reviewer)
    times = iter([pending.expires_at - timedelta(seconds=1), pending.expires_at])

    class Clock:
        @staticmethod
        def now(tz):
            return next(times)

    monkeypatch.setattr(approval_service, "datetime", Clock)
    result = approve_approval(
        sessions,
        reviewer,
        approval_id,
        expected_payload_hash=fingerprint(sessions, requester),
    )
    assert (result.status, result.execution_status) == ("expired", "not_executed")
    with sessions() as db:
        assert db.scalar(select(Refund)) is None


def test_approval_unauthorized_and_cross_tenant(sessions):
    requester, _, _, approval_id = setup_review(sessions)
    _, other, _, _ = setup_review(sessions)
    digest = fingerprint(sessions, requester)
    with pytest.raises(ApprovalError, match="review unauthorized"):
        approve_approval(sessions, requester, approval_id, expected_payload_hash=digest)
    with pytest.raises(ApprovalError, match="approval unavailable"):
        approve_approval(sessions, other, approval_id, expected_payload_hash=digest)


def test_inconsistent_refund_blocks_approval_and_expiry(sessions):
    requester, reviewer, _, approval_id = setup_review(sessions)
    digest = fingerprint(sessions, requester)
    with sessions.begin() as db:
        db.add(
            Refund(
                tenant_id=requester.tenant_id,
                request_id="review",
                order_id="A",
                amount=15000,
            )
        )
    with pytest.raises(ApprovalError, match="invalid approval state"):
        approve_approval(sessions, reviewer, approval_id, expected_payload_hash=digest)
    age_approval(sessions, approval_id)
    with pytest.raises(ApprovalError, match="invalid approval state"):
        expire_approval(sessions, reviewer, approval_id)
    with sessions() as db:
        assert db.get(Approval, approval_id).status == "pending"
        assert len(db.scalars(select(Refund)).all()) == 1


def test_approval_execution_rolls_back(sessions):
    requester, reviewer, _, approval_id = setup_review(sessions)
    digest = fingerprint(sessions, requester)

    def fail(*args):
        raise RuntimeError("audit unavailable")

    event.listen(AuditLog, "before_insert", fail)
    try:
        with pytest.raises(RuntimeError, match="audit unavailable"):
            approve_approval(
                sessions, reviewer, approval_id, expected_payload_hash=digest
            )
    finally:
        event.remove(AuditLog, "before_insert", fail)
    with sessions() as db:
        assert db.get(Approval, approval_id).status == "pending"
        assert (
            db.get(ActionLedger, (requester.tenant_id, "review")).execution_status
            == "pending"
        )
        assert db.scalar(select(Refund)) is None
    assert (
        approve_approval(
            sessions, reviewer, approval_id, expected_payload_hash=digest
        ).status
        == "approved"
    )


def close_review(
    factory, requester, reviewer, approval_id, status, reason="Not required"
):
    if status == "rejected":
        return reject_approval(
            factory,
            reviewer,
            approval_id,
            expected_payload_hash=fingerprint(factory, requester),
            reason=reason,
        )
    return cancel_approval(factory, requester, approval_id, reason=reason)


def exercise_terminal(factory, status):
    requester, reviewer, _, approval_id = setup_review(factory)
    digest = fingerprint(factory, requester)
    result = close_review(factory, requester, reviewer, approval_id, status)
    assert (result.status, result.execution_status, result.replayed) == (
        status,
        "not_executed",
        False,
    )
    repeated = close_review(
        factory, requester, reviewer, approval_id, status, "Changed reason"
    )
    assert repeated.status == status and repeated.replayed
    result = approve_approval(
        factory, reviewer, approval_id, expected_payload_hash=digest
    )
    assert result.status == status and result.replayed
    other = "cancelled" if status == "rejected" else "rejected"
    assert (
        close_review(factory, requester, reviewer, approval_id, other).status == status
    )
    assert list_pending_approvals(factory, reviewer) == []
    (history,) = list_requested_approvals(factory, requester)
    assert (history.status, history.execution_status, history.comments) == (
        status,
        "not_executed",
        "Not required",
    )
    with factory() as db:
        approval = db.get(Approval, approval_id)
        actor = reviewer if status == "rejected" else requester
        if status == "rejected":
            assert (
                approval.reviewed_by == reviewer.actor_id
                and approval.reviewed_at is not None
            )
            assert approval.cancelled_by is None and approval.cancelled_at is None
        else:
            assert (
                approval.cancelled_by == requester.actor_id
                and approval.cancelled_at is not None
            )
            assert approval.reviewed_by is None and approval.reviewed_at is None
        ledger = db.get(ActionLedger, (requester.tenant_id, "review"))
        assert (ledger.decision, ledger.execution_status) == ("review", "not_executed")
        (audit,) = db.scalars(
            select(AuditLog).where(
                AuditLog.tenant_id == requester.tenant_id,
                AuditLog.event_type == f"approval_{status}",
            )
        ).all()
        assert audit.actor_id == actor.actor_id and audit.reason == "Not required"
        assert audit.event_metadata["previous_status"] == "pending"
        assert audit.policy_version_id == ledger.policy_version_id
        assert (
            db.scalar(select(Refund).where(Refund.tenant_id == requester.tenant_id))
            is None
        )

    replay = submit_action(
        factory, requester, "review", Action(tool="refund", order="A", amount=15000)
    )
    assert (replay.approval_status, replay.execution_status) == (status, "not_executed")


@pytest.mark.parametrize("status", ["rejected", "cancelled"])
def test_terminal_states(sessions, status):
    exercise_terminal(sessions, status)


def test_approved_refund_cannot_be_undone(sessions):
    requester, reviewer, _, approval_id = setup_review(sessions)
    assert (
        approve_approval(
            sessions,
            reviewer,
            approval_id,
            expected_payload_hash=fingerprint(sessions, requester),
        ).status
        == "approved"
    )
    for status in ("rejected", "cancelled"):
        result = close_review(sessions, requester, reviewer, approval_id, status)
        assert (result.status, result.execution_status, result.replayed) == (
            "approved",
            "succeeded",
            True,
        )
    with sessions() as db:
        assert len(db.scalars(select(Refund)).all()) == 1
        assert db.get(Approval, approval_id).comments is None


def test_own_access_and_cancellation_scope(sessions):
    requester, reviewer, _, approval_id = setup_review(sessions)
    other, _, _, other_id = setup_review(sessions)
    colleague = add_reviewer(sessions, requester.tenant_id, role="support")
    assert [
        row.approval_id for row in list_requested_approvals(sessions, requester)
    ] == [approval_id]
    assert [row.approval_id for row in list_requested_approvals(sessions, other)] == [
        other_id
    ]
    assert list_requested_approvals(sessions, colleague) == []
    for who in (colleague, reviewer, other):
        with pytest.raises(ApprovalError, match="approval unavailable"):
            cancel_approval(sessions, who, approval_id, reason="Not mine")
    with sessions.begin() as db:
        db.get(Actor, (requester.tenant_id, requester.actor_id)).role = "guest"
    assert (
        cancel_approval(sessions, requester, approval_id, reason="Withdrawn").status
        == "cancelled"
    )


def test_rejection_requires_independent_human(sessions):
    requester, reviewer, _, approval_id = setup_review(sessions)
    digest = fingerprint(sessions, requester)
    agent = add_reviewer(sessions, requester.tenant_id, actor_type="agent")
    _, other, _, _ = setup_review(sessions)
    for who, message in (
        (agent, "review unauthorized"),
        (other, "approval unavailable"),
        (requester, "review unauthorized"),
    ):
        with pytest.raises(ApprovalError, match=message):
            reject_approval(
                sessions, who, approval_id, expected_payload_hash=digest, reason="No"
            )
    with pytest.raises(ApprovalError, match="approval payload changed"):
        reject_approval(
            sessions, reviewer, approval_id, expected_payload_hash="stale", reason="No"
        )
    with sessions.begin() as db:
        db.get(Actor, (requester.tenant_id, requester.actor_id)).role = "approver"
    with pytest.raises(ApprovalError, match="approval unavailable"):
        reject_approval(
            sessions, requester, approval_id, expected_payload_hash=digest, reason="No"
        )


def test_inactive_requester_cannot_cancel_or_list(sessions):
    requester, _, _, approval_id = setup_review(sessions)
    with sessions.begin() as db:
        db.get(Actor, (requester.tenant_id, requester.actor_id)).is_active = False
    with pytest.raises(ApprovalError, match="cancellation unauthorized"):
        cancel_approval(sessions, requester, approval_id, reason="Withdrawn")
    with pytest.raises(ApprovalError, match="request access unauthorized"):
        list_requested_approvals(sessions, requester)


@pytest.mark.parametrize("status", ["cancelled", "rejected"])
def test_expiry_takes_precedence(sessions, status):
    requester, reviewer, _, approval_id = setup_review(sessions)
    age_approval(sessions, approval_id)
    result = close_review(sessions, requester, reviewer, approval_id, status)
    assert (result.status, result.execution_status) == ("expired", "not_executed")
    with sessions() as db:
        approval = db.get(Approval, approval_id)
        assert approval.cancelled_by is None and approval.reviewed_by is None


@pytest.mark.parametrize("reason", ["", "   ", "x" * 2001, "bad\x00value", None])
def test_terminal_requires_valid_reason(sessions, reason):
    requester, reviewer, _, approval_id = setup_review(sessions)
    for status in ("rejected", "cancelled"):
        with pytest.raises(ApprovalError, match="invalid decision reason"):
            close_review(sessions, requester, reviewer, approval_id, status, reason)
    with sessions() as db:
        assert db.get(Approval, approval_id).status == "pending"


@pytest.mark.parametrize("status", ["rejected", "cancelled"])
def test_terminal_audit_failure_rolls_back(sessions, status):
    requester, reviewer, _, approval_id = setup_review(sessions)

    def fail(*args):
        raise RuntimeError("audit unavailable")

    event.listen(AuditLog, "before_insert", fail)
    try:
        with pytest.raises(RuntimeError, match="audit unavailable"):
            close_review(sessions, requester, reviewer, approval_id, status)
    finally:
        event.remove(AuditLog, "before_insert", fail)
    with sessions() as db:
        assert db.get(Approval, approval_id).status == "pending"
        assert (
            db.get(ActionLedger, (requester.tenant_id, "review")).execution_status
            == "pending"
        )
    assert (
        close_review(sessions, requester, reviewer, approval_id, status).status
        == status
    )


def test_cli_approval_workflow(sessions):
    requester, reviewer, _, approval_id = setup_review(sessions)
    parser = build_parser()

    def run(who, *args):
        return execute(
            sessions,
            parser.parse_args(
                [
                    "--tenant-id",
                    str(who.tenant_id),
                    "--actor-id",
                    str(who.actor_id),
                    *args,
                ]
            ),
        )

    (pending,), code = run(reviewer, "pending")
    assert code == 0 and pending["approval_id"] == approval_id
    (mine,), code = run(requester, "mine")
    assert code == 0 and mine["status"] == "pending"
    result, code = run(
        reviewer,
        "reject",
        str(approval_id),
        "--payload-hash",
        pending["payload_hash"],
        "--reason",
        "Not required",
    )
    assert code == 0 and result["status"] == "rejected"
    result, code = run(
        reviewer, "approve", str(approval_id), "--payload-hash", pending["payload_hash"]
    )
    assert code == 1 and result["status"] == "rejected"
    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "--tenant-id",
                str(requester.tenant_id),
                "--actor-id",
                str(requester.actor_id),
                "cancel",
                str(approval_id),
            ]
        )


@pytest.mark.parametrize("status", ["approved", "rejected", "cancelled", "expired"])
def test_gateway_reports_review_lifecycle(sessions, status):
    requester, reviewer, _, approval_id = setup_review(sessions)
    action = Action(tool="refund", order="A", amount=15000)
    pending = submit_action(sessions, requester, "review", action)
    assert (
        pending.decision,
        pending.execution_status,
        pending.approval_status,
        pending.approval_id,
    ) == ("replay", "pending", "pending", approval_id)
    if status == "approved":
        approve_approval(
            sessions,
            reviewer,
            approval_id,
            expected_payload_hash=fingerprint(sessions, requester),
        )
    elif status == "expired":
        age_approval(sessions, approval_id)
        expire_approval(sessions, reviewer, approval_id)
    else:
        close_review(sessions, requester, reviewer, approval_id, status)
    final = submit_action(sessions, requester, "review", action)
    expected = "succeeded" if status == "approved" else "not_executed"
    assert (
        final.decision,
        final.execution_status,
        final.approval_status,
        final.approval_id,
    ) == ("replay", expected, status, approval_id)
    with sessions() as db:
        audits = db.scalars(
            select(AuditLog).where(AuditLog.event_type == "retry")
        ).all()
        assert {row.event_metadata["approval_status"] for row in audits} == {
            "pending",
            status,
        }
        assert len(db.scalars(select(Refund)).all()) == int(status == "approved")


def test_cross_actor_retry_cannot_read_approval_outcome(sessions):
    requester, reviewer, _, approval_id = setup_review(sessions)
    colleague = add_reviewer(sessions, requester.tenant_id, role="support")
    action = Action(tool="refund", order="A", amount=15000)
    for _ in range(2):
        result = submit_action(sessions, colleague, "review", action)
        assert (result.decision, result.reason) == ("deny", "request ID conflict")
        assert result.approval_id is None and result.execution_status is None
        approve_approval(
            sessions,
            reviewer,
            approval_id,
            expected_payload_hash=fingerprint(sessions, requester),
        )
    with sessions() as db:
        assert len(db.scalars(select(Refund)).all()) == 1


@pytest.mark.parametrize(
    "tamper",
    [
        "missing_approval",
        "wrong_status",
        "unexpected_refund",
        "missing_refund",
        "wrong_refund",
        "wrong_canceller",
    ],
)
def test_gateway_replay_fails_closed_on_inconsistent_state(sessions, tamper):
    requester, reviewer, _, approval_id = setup_review(sessions)
    key = (requester.tenant_id, "review")
    if tamper in ("missing_refund", "wrong_refund"):
        approve_approval(
            sessions,
            reviewer,
            approval_id,
            expected_payload_hash=fingerprint(sessions, requester),
        )
    if tamper == "wrong_canceller":
        close_review(sessions, requester, reviewer, approval_id, "cancelled")
    with sessions.begin() as db:
        if tamper == "missing_approval":
            db.delete(db.get(Approval, approval_id))
        elif tamper == "wrong_status":
            db.get(ActionLedger, key).execution_status = "succeeded"
        elif tamper == "unexpected_refund":
            db.add(
                Refund(tenant_id=key[0], request_id=key[1], order_id="A", amount=15000)
            )
        elif tamper == "wrong_canceller":
            db.get(Approval, approval_id).cancelled_by = reviewer.actor_id
        else:
            refund = db.scalar(select(Refund))
            if tamper == "missing_refund":
                db.delete(refund)
            else:
                refund.amount = 1
    result = submit_action(
        sessions, requester, "review", Action(tool="refund", order="A", amount=15000)
    )
    assert (result.decision, result.reason) == ("deny", "invalid action state")
    assert result.execution_status is None and result.approval_id is None
    if tamper == "unexpected_refund":
        assert list_pending_approvals(sessions, reviewer) == []
    if tamper in ("wrong_refund", "wrong_canceller"):
        with pytest.raises(ApprovalError, match="invalid approval state"):
            cancel_approval(sessions, requester, approval_id, reason="Withdrawn")


def test_approval_fails_closed_on_corrupt_active_policy(sessions):
    requester, reviewer, admin, approval_id = setup_review(sessions)
    with sessions.begin() as db:
        policy = PolicyVersion(
            tenant_id=requester.tenant_id,
            version=2,
            configuration={},
            created_by=admin.actor_id,
            activated_at=datetime.now(UTC),
        )
        db.add(policy)
        db.flush()
        policy_id = policy.policy_version_id
    result = approve_approval(
        sessions,
        reviewer,
        approval_id,
        expected_payload_hash=fingerprint(sessions, requester),
    )
    assert (result.status, result.reason) == ("pending", "invalid policy")
    with sessions() as db:
        assert db.scalar(select(Refund)) is None
        audit = db.scalar(
            select(AuditLog).where(AuditLog.event_type == "approval_blocked")
        )
        assert audit.policy_version_id == policy_id


def test_api_reports_approval_status_without_public_review_endpoint(sessions):
    requester, _, _, _ = setup_shop(sessions)
    reviewer = add_reviewer(sessions, requester.tenant_id)
    with TestClient(
        create_app(sessions=sessions, auth_required=False, identity=requester)
    ) as client:

        def send():
            return client.post(
                "/v1/actions",
                headers={"Idempotency-Key": "review"},
                json={"tool": "refund", "order": "A", "amount": 15000},
            ).json()

        initial = send()
        (pending,) = list_pending_approvals(sessions, reviewer)
        assert (
            initial["decision"],
            initial["execution_status"],
            initial["approval_status"],
            initial["approval_id"],
        ) == ("review", "pending", "pending", str(pending.approval_id))
        assert (
            client.post(
                f"/v1/approvals/{pending.approval_id}/approve", json={}
            ).status_code
            == 404
        )
        cancel_approval(sessions, requester, pending.approval_id, reason="Withdrawn")
        replay = send()
        assert (
            replay["decision"],
            replay["execution_status"],
            replay["approval_status"],
        ) == ("replay", "not_executed", "cancelled")


@pytest.mark.skipif(
    os.getenv("AGENTGUARD_TEST_POSTGRES") != "1", reason="requires migrated PostgreSQL"
)
def test_live_approval_expiry():
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            outer = conn.begin()
            try:
                exercise_expiry(
                    sessionmaker(conn, join_transaction_mode="create_savepoint")
                )
            finally:
                outer.rollback()
    finally:
        engine.dispose()


@pytest.mark.skipif(
    os.getenv("AGENTGUARD_TEST_POSTGRES") != "1", reason="requires migrated PostgreSQL"
)
def test_live_approval_execution():
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            outer = conn.begin()
            try:
                exercise_approval(
                    sessionmaker(conn, join_transaction_mode="create_savepoint")
                )
            finally:
                outer.rollback()
    finally:
        engine.dispose()


@pytest.mark.skipif(
    os.getenv("AGENTGUARD_TEST_POSTGRES") != "1", reason="requires migrated PostgreSQL"
)
def test_live_terminal_transitions():
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            outer = conn.begin()
            try:
                factory = sessionmaker(conn, join_transaction_mode="create_savepoint")
                exercise_terminal(factory, "rejected")
                exercise_terminal(factory, "cancelled")
            finally:
                outer.rollback()
    finally:
        engine.dispose()
