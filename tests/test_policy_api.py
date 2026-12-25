import os
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import create_db_engine
from app.main import create_app
from app.models import ActionLedger, Actor, AuditLog, Base, Order, PolicyVersion, Tenant
from app.schemas.policies import PolicyConfig
from app.services.auth import issue_api_key, set_password
from app.services.policies import publish_policy
from app.services.postgres import Identity

ROOT = "/v2/policies"
SECRET = "policy-test-secret-" * 3
PASSWORD = "test policy password"


def config(version=1, limit=10000):
    return {
        "version": version,
        "currency": "AED",
        "refund": {
            "allowed_roles": ["support"],
            "automatic_cumulative_limit": limit,
            "require_approval_above_limit": True,
        },
    }


def document(version=1, limit=10000):
    return {"yaml": yaml.safe_dump(config(version, limit))}


def provision(sessions):
    shop, other, empty = [Identity(uuid4(), uuid4()) for _ in range(3)]
    support, agent = [Identity(shop.tenant_id, uuid4()) for _ in range(2)]
    with sessions.begin() as db:
        db.add_all(
            [Tenant(tenant_id=i.tenant_id, name="Test") for i in (shop, other, empty)]
        )
        db.flush()
        for identity, role, kind in [
            (shop, "policy_admin", "human"),
            (other, "policy_admin", "human"),
            (empty, "policy_admin", "human"),
            (support, "support", "human"),
            (agent, "policy_admin", "agent"),
        ]:
            db.add(
                Actor(
                    tenant_id=identity.tenant_id,
                    actor_id=identity.actor_id,
                    name="Actor",
                    role=role,
                    actor_type=kind,
                )
            )
        db.add(
            Order(
                tenant_id=shop.tenant_id,
                order_id="A",
                paid_amount=30000,
                currency="AED",
            )
        )
        db.flush()
        for identity in (shop, other, empty, support):
            set_password(db, identity, PASSWORD)
        key = issue_api_key(db, agent)
        publish_policy(db, shop, PolicyConfig.model_validate(config()))
        publish_policy(db, other, PolicyConfig.model_validate(config(1, 2000)))
    return shop, other, empty, support, key


def login(api, identity):
    result = api.post(
        "/auth/login",
        json={
            "tenant_id": str(identity.tenant_id),
            "actor_id": str(identity.actor_id),
            "password": PASSWORD,
        },
    )
    assert result.status_code == 200
    return {"Authorization": "Bearer " + result.json()["access_token"]}


@pytest.fixture
def setup():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        Base.metadata.create_all(conn)
    sessions = sessionmaker(engine)
    identities = provision(sessions)
    try:
        with TestClient(create_app(sessions=sessions, jwt_secret=SECRET)) as api:
            yield api, sessions, identities
    finally:
        engine.dispose()


def test_policy_lifecycle(setup):
    api, sessions, (shop, other, _, support, _) = setup
    admin = login(api, shop)
    user = login(api, support)
    first = api.get(ROOT + "/active", headers=admin).json()
    assert first["configuration"] == config()

    # The same authenticated gateway must use the newly active version.
    def refund(key, amount):
        return api.post(
            "/v1/actions",
            headers=user | {"Idempotency-Key": key},
            json={"tool": "refund", "order": "A", "amount": amount},
        ).json()

    assert refund("first", 5000)["decision"] == "allow"
    draft = api.post(ROOT + "/validate", headers=admin, json=document(2, 1000)).json()
    assert draft["valid"] and draft["publishable"] and draft["next_version"] == 2
    assert api.get(ROOT + "/active", headers=admin).json() == first
    second = api.post(ROOT + "/publish", headers=admin, json=document(2, 1000)).json()
    assert second["version"] == 2 and second["created_by"] == str(shop.actor_id)
    assert (
        api.post(ROOT + "/publish", headers=admin, json=document(2, 1000)).json()
        == second
    )
    assert refund("second", 100)["decision"] == "review"
    assert (
        api.post(ROOT + "/publish", headers=admin, json=document(2, 3000)).status_code
        == 409
    )
    restored = api.post(
        ROOT + "/restore", headers=admin, json={"source_version": 1, "new_version": 3}
    ).json()
    assert restored["configuration"] == config(3)
    assert (
        api.post(
            ROOT + "/restore",
            headers=admin,
            json={"source_version": 1, "new_version": 3},
        ).json()
        == restored
    )
    assert refund("third", 100)["decision"] == "allow"
    assert api.get(ROOT + "/versions/1", headers=admin).json() == first | {
        "status": "historical"
    }
    page = api.get(ROOT + "?limit=2", headers=admin).json()
    assert [p["version"] for p in page["items"]] == [3, 2] and page[
        "next_before_version"
    ] == 2
    next_page = api.get(ROOT + "?before_version=2", headers=admin).json()
    assert [p["version"] for p in next_page["items"]] == [1] and next_page[
        "next_before_version"
    ] is None
    assert api.get(ROOT + "/active", headers=login(api, other)).json()[
        "configuration"
    ] == config(1, 2000)
    with sessions() as db:
        audits = db.scalars(
            select(AuditLog).where(
                AuditLog.tenant_id == shop.tenant_id,
                AuditLog.event_type == "policy_activated",
            )
        ).all()
        assert len(audits) == 3
        assert (
            next(a for a in audits if a.event_metadata["version"] == 3).event_metadata[
                "restored_from_version"
            ]
            == 1
        )
        ledger = db.scalars(
            select(ActionLedger).where(ActionLedger.tenant_id == shop.tenant_id)
        ).all()
        assert {row.request_id: str(row.policy_version_id) for row in ledger} == {
            "first": first["policy_version_id"],
            "second": second["policy_version_id"],
            "third": restored["policy_version_id"],
        }


def test_all_routes_require_human_policy_admin(setup):
    api, sessions, (shop, _, _, support, key) = setup
    user = login(api, support)
    agent = {"Authorization": "Bearer " + key}
    routes = [
        ("GET", ROOT, None),
        ("GET", ROOT + "/active", None),
        ("GET", ROOT + "/versions/1", None),
        ("POST", ROOT + "/validate", document(2)),
        ("POST", ROOT + "/publish", document(2)),
        ("POST", ROOT + "/restore", {"source_version": 1, "new_version": 2}),
    ]
    for method, path, data in routes:
        for headers, status in [({}, 401), (user, 403), (agent, 403)]:
            assert (
                api.request(method, path, headers=headers, json=data).status_code
                == status
            )
    admin = login(api, shop)
    with sessions.begin() as db:
        db.get(Actor, (shop.tenant_id, shop.actor_id)).role = "support"
    assert api.get(ROOT, headers=admin).status_code == 403


def test_tenant_spoofing_and_missing_versions(setup):
    api, _, (shop, other, empty, _, _) = setup
    admin = login(api, shop)
    foreign = login(api, other)
    assert (
        api.post(ROOT + "/publish", headers=admin, json=document(2)).status_code == 200
    )
    spoof = foreign | {
        "X-AgentGuard-Tenant": str(shop.tenant_id),
        "X-AgentGuard-Actor": str(shop.actor_id),
    }
    assert api.get(ROOT, headers=spoof).status_code == 409
    assert (
        api.post(ROOT + "/publish", headers=spoof, json=document(3)).status_code == 409
    )
    assert api.get(ROOT + "/versions/2", headers=foreign).status_code == 404
    assert (
        api.post(
            ROOT + "/restore",
            headers=foreign,
            json={"source_version": 2, "new_version": 3},
        ).status_code
        == 404
    )
    assert (
        api.post(
            ROOT + "/publish",
            headers=foreign,
            json=document(2) | {"tenant_id": str(shop.tenant_id)},
        ).status_code
        == 422
    )
    new_admin = login(api, empty)
    assert api.get(ROOT + "/active", headers=new_admin).status_code == 404
    assert api.get(ROOT, headers=new_admin).json() == {
        "items": [],
        "next_before_version": None,
    }
    assert (
        api.post(ROOT + "/publish", headers=new_admin, json=document()).status_code
        == 200
    )


def test_validation_and_version_conflicts(setup):
    api, _, (shop, _, _, _, _) = setup
    admin = login(api, shop)
    for bad in [
        "version: 2\nversion: 3",
        "x: &a 2\ny: *a",
        "!!python/object:bad {}",
        yaml.safe_dump(config(2) | {"currency": "USD"}),
        " " * 65537,
        document(2)["yaml"].replace("true", "false"),
    ]:
        for endpoint in ("/validate", "/publish"):
            assert (
                api.post(ROOT + endpoint, headers=admin, json={"yaml": bad}).status_code
                == 422
            )
    assert (
        api.post(ROOT + "/validate", headers=admin, json=document(3)).json()[
            "publishable"
        ]
        is False
    )
    assert (
        api.post(ROOT + "/publish", headers=admin, json=document(3)).status_code == 409
    )
    for body, code in [
        ({"source_version": 1, "new_version": 1}, 409),
        ({"source_version": 2, "new_version": 3}, 404),
        ({"source_version": 1, "new_version": 3}, 409),
        ({"source_version": True, "new_version": 2}, 422),
    ]:
        assert api.post(ROOT + "/restore", headers=admin, json=body).status_code == code
    assert api.get(ROOT + "?limit=101", headers=admin).status_code == 422
    assert api.get(ROOT + "/active", headers=admin).json()["version"] == 1


def test_policy_write_rolls_back_if_audit_fails(setup):
    api, sessions, (shop, _, _, _, _) = setup
    admin = login(api, shop)

    def fail(*args):
        raise SQLAlchemyError("synthetic audit failure")

    event.listen(AuditLog, "before_insert", fail)
    try:
        assert (
            api.post(ROOT + "/publish", headers=admin, json=document(2)).status_code
            == 503
        )
    finally:
        event.remove(AuditLog, "before_insert", fail)
    with sessions() as db:
        assert (
            db.scalar(
                select(PolicyVersion).where(
                    PolicyVersion.tenant_id == shop.tenant_id,
                    PolicyVersion.version == 2,
                )
            )
            is None
        )
    assert api.get(ROOT + "/active", headers=admin).json()["version"] == 1


def test_live_policy_management():
    if os.getenv("AGENTGUARD_TEST_POSTGRES") != "1":
        pytest.skip("requires migrated PostgreSQL")
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            transaction = conn.begin()
            try:
                sessions = sessionmaker(conn, join_transaction_mode="create_savepoint")
                shop, other, _, _, _ = provision(sessions)
                with TestClient(
                    create_app(sessions=sessions, jwt_secret=SECRET)
                ) as api:
                    admin = login(api, shop)
                    assert (
                        api.post(
                            ROOT + "/publish", headers=admin, json=document(2, 1000)
                        ).status_code
                        == 200
                    )
                    assert api.post(
                        ROOT + "/restore",
                        headers=admin,
                        json={"source_version": 1, "new_version": 3},
                    ).json()["configuration"] == config(3)
                    assert (
                        api.get(ROOT, headers=login(api, other)).json()["items"][0][
                            "version"
                        ]
                        == 1
                    )
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


def test_restore_retry_requires_original_source(setup):
    api, _, (shop, _, _, _, _) = setup
    admin = login(api, shop)
    assert (
        api.post(ROOT + "/publish", headers=admin, json=document(2)).status_code == 200
    )
    assert (
        api.post(
            ROOT + "/restore",
            headers=admin,
            json={"source_version": 1, "new_version": 2},
        ).status_code
        == 409
    )
    assert (
        api.post(
            ROOT + "/restore",
            headers=admin,
            json={"source_version": 1, "new_version": 3},
        ).status_code
        == 200
    )
    assert (
        api.post(
            ROOT + "/restore",
            headers=admin,
            json={"source_version": 2, "new_version": 3},
        ).status_code
        == 409
    )


def test_corrupt_active_policy_never_falls_back(setup):
    from datetime import UTC, datetime

    api, sessions, (shop, _, _, _, _) = setup
    admin = login(api, shop)
    with sessions.begin() as db:
        db.add(
            PolicyVersion(
                tenant_id=shop.tenant_id,
                created_by=shop.actor_id,
                version=2,
                configuration={},
                activated_at=datetime.now(UTC),
            )
        )
    assert api.get(ROOT + "/active", headers=admin).status_code == 409
    assert api.get(ROOT + "/versions/2", headers=admin).status_code == 409
    assert (
        api.post(
            ROOT + "/restore",
            headers=admin,
            json={"source_version": 2, "new_version": 3},
        ).status_code
        == 409
    )
    assert api.post(
        ROOT + "/restore", headers=admin, json={"source_version": 1, "new_version": 3}
    ).json()["configuration"] == config(3)
