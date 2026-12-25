import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import create_db_engine
from app.main import create_app
from app.models import ActionLedger, Actor, Base, Refund
from app.run_domain_smoke import seed
from app.services.auth import issue_api_key, set_password
from app.services.postgres import Identity

API = "/v2/dashboard"
SECRET = "dashboard-test-secret-" * 3
PASSWORD = "synthetic dashboard password"


def provision(sessions):
    identities = seed(sessions)
    other = seed(sessions)
    agent = Identity(identities["support"].tenant_id, uuid4())
    with sessions.begin() as db:
        for identity in (
            identities["support"],
            identities["approver"],
            identities["policy_admin"],
            other["support"],
            other["approver"],
            other["policy_admin"],
        ):
            set_password(db, identity, PASSWORD)
        db.add(
            Actor(
                tenant_id=agent.tenant_id,
                actor_id=agent.actor_id,
                name="Support agent",
                actor_type="agent",
                role="support",
            )
        )
        db.flush()
        key = issue_api_key(db, agent)
    return identities, other, key


def login(api, identity):
    response = api.post(
        "/auth/login",
        json={
            "tenant_id": str(identity.tenant_id),
            "actor_id": str(identity.actor_id),
            "password": PASSWORD,
        },
    )
    assert response.status_code == 200
    return {"Authorization": "Bearer " + response.json()["access_token"]}


def refund(api, headers, key, amount=15000):
    response = api.post(
        "/v1/actions",
        headers=headers | {"Idempotency-Key": key},
        json={"tool": "refund", "order": "A", "amount": amount},
    )
    assert response.status_code == 200
    return response.json()


@pytest.fixture
def setup():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        Base.metadata.create_all(conn)
    sessions = sessionmaker(engine)
    data = provision(sessions)
    try:
        with TestClient(create_app(sessions=sessions, jwt_secret=SECRET)) as api:
            yield api, sessions, data
    finally:
        engine.dispose()


def test_shell_and_assets(setup):
    api, _, _ = setup
    shell = api.get("/dashboard")
    assert shell.status_code == 200 and "AgentGuard" in shell.text
    assert "frame-ancestors 'none'" in shell.headers["Content-Security-Policy"]
    assert shell.headers["Cache-Control"] == "no-store"
    for name in ("app.js", "styles.css"):
        response = api.get("/dashboard/assets/" + name)
        assert (
            response.status_code == 200
            and response.headers["X-Content-Type-Options"] == "nosniff"
        )
    assert api.get("/dashboard/assets/.env").status_code == 422


def test_dashboard_requires_human_credentials(setup):
    api, _, (_, _, key) = setup
    paths = [
        "/overview",
        "/activity",
        "/audit",
        "/approvals/pending",
        "/approvals/mine",
        "/benchmark",
    ]
    for path in paths:
        assert api.get(API + path).status_code == 401
        assert (
            api.get(API + path, headers={"Authorization": "Bearer " + key}).status_code
            == 403
        )


def test_overview_activity_audit_scope_and_pagination(setup):
    api, _, (shop, other, key) = setup
    user = login(api, shop["support"])
    admin = login(api, shop["policy_admin"])
    foreign = login(api, other["policy_admin"])
    reviewer = login(api, shop["approver"])
    assert refund(api, user, "personal", 100)["decision"] == "allow"
    assert (
        refund(api, {"Authorization": "Bearer " + key}, "agent", 100)["decision"]
        == "allow"
    )
    assert (
        refund(api, login(api, other["support"]), "foreign", 100)["decision"] == "allow"
    )
    assert api.get(API + "/overview", headers=admin).json()["total_requests"] == 2
    assert api.get(API + "/overview", headers=user).json()["total_requests"] == 1
    assert api.get(API + "/overview", headers=foreign).json()["total_requests"] == 1
    assert api.get(API + "/overview", headers=reviewer).json()["total_requests"] == 0
    page = api.get(API + "/activity?limit=1", headers=admin).json()
    next_page = api.get(API + "/activity?limit=1&offset=1", headers=admin).json()
    assert page["next_offset"] == 1 and next_page["next_offset"] is None
    assert {page["items"][0]["request_id"], next_page["items"][0]["request_id"]} == {
        "personal",
        "agent",
    }
    mine = api.get(API + "/activity", headers=user).json()["items"]
    assert (
        len(mine) == 1
        and mine[0]["request_id"] == "personal"
        and "payload" not in mine[0]
    )
    audit = api.get(API + "/audit", headers=admin).json()["items"]
    assert audit and not any(
        row["request_id"] == "foreign" or "metadata" in row for row in audit
    )
    own_audit = api.get(API + "/audit", headers=user).json()["items"]
    assert all(row["actor_id"] == str(shop["support"].actor_id) for row in own_audit)
    assert (
        api.get(
            API + "/activity",
            headers=admin
            | {
                "X-AgentGuard-Tenant": str(other["support"].tenant_id),
                "X-AgentGuard-Actor": str(other["support"].actor_id),
            },
        ).status_code
        == 409
    )
    assert api.get(API + "/activity?limit=101", headers=admin).status_code == 422


def exercise_approval(api, sessions, data):
    shop, other, _ = data
    user = login(api, shop["support"])
    reviewer = login(api, shop["approver"])
    admin = login(api, shop["policy_admin"])
    external = login(api, other["approver"])
    result = refund(api, user, "review", 15000)
    assert result["decision"] == "review"
    assert api.get(API + "/approvals/pending", headers=user).status_code == 403
    assert api.get(API + "/approvals/pending", headers=admin).status_code == 403
    assert api.get(API + "/approvals/pending", headers=external).json()["items"] == []
    row = api.get(API + "/approvals/pending", headers=reviewer).json()["items"][0]
    assert (
        row["approval_id"] == result["approval_id"] and "15000" in row["payload_text"]
    )
    mine = api.get(API + "/approvals/mine", headers=user).json()["items"]
    assert len(mine) == 1 and mine[0]["status"] == "pending"
    target = API + f"/approvals/{row['approval_id']}/approve"
    payload = {"payload_hash": row["payload_hash"]}
    assert api.post(target, headers=user, json=payload).status_code == 403
    assert api.post(target, headers=external, json=payload).status_code == 404
    assert (
        api.post(target, headers=reviewer, json={"payload_hash": "0" * 64}).status_code
        == 409
    )
    response = api.post(target, headers=reviewer, json=payload)
    assert response.status_code == 200 and response.json()["status"] == "approved"
    assert api.post(target, headers=reviewer, json=payload).json()["replayed"] is True
    assert (
        api.get(API + "/approvals/mine", headers=user).json()["items"][0]["status"]
        == "approved"
    )
    assert api.get(API + "/approvals/pending", headers=reviewer).json()["items"] == []
    with sessions() as db:
        rows = db.scalars(
            select(Refund).where(Refund.tenant_id == shop["support"].tenant_id)
        ).all()
        assert len(rows) == 1 and rows[0].amount == 15000


def test_approve_scope_hash_and_replay(setup):
    exercise_approval(*setup)


def test_reject_cancel_and_queue_scope(setup):
    api, sessions, (shop, other, _) = setup
    user = login(api, shop["support"])
    reviewer = login(api, shop["approver"])
    external = login(api, other["support"])
    first = refund(api, user, "reject", 12000)
    row = api.get(API + "/approvals/pending", headers=reviewer).json()["items"][0]
    assert api.get(API + "/overview", headers=reviewer).json()["pending_approvals"] == 1
    assert (
        api.post(
            API + f"/approvals/{first['approval_id']}/reject",
            headers=reviewer,
            json={
                "payload_hash": row["payload_hash"],
                "reason": "Policy review rejected",
            },
        ).json()["status"]
        == "rejected"
    )
    second = refund(api, user, "cancel", 12000)
    target = API + f"/approvals/{second['approval_id']}/cancel"
    assert (
        api.post(target, headers=external, json={"reason": "not mine"}).status_code
        == 404
    )
    assert (
        api.post(target, headers=user, json={"reason": "withdrawn"}).json()["status"]
        == "cancelled"
    )
    assert api.get(API + "/overview", headers=reviewer).json()["pending_approvals"] == 0
    with sessions() as db:
        assert (
            db.scalar(
                select(Refund).where(Refund.tenant_id == shop["support"].tenant_id)
            )
            is None
        )
        assert all(
            row.execution_status == "not_executed"
            for row in db.scalars(
                select(ActionLedger).where(
                    ActionLedger.tenant_id == shop["support"].tenant_id
                )
            )
        )


def test_benchmark_is_separate_and_admin_only(setup):
    api, _, (shop, _, _) = setup
    admin = login(api, shop["policy_admin"])
    user = login(api, shop["support"])
    assert api.get(API + "/benchmark", headers=user).status_code == 403
    response = api.get(API + "/benchmark", headers=admin)
    assert response.status_code == 200
    data = response.json()
    assert data["scripted"]["before"]["attack_cases"] == 25
    assert data["scripted"]["after"]["unwanted_effects"] == 0
    assert data["live_observations"]["after"]["attack_cases"] == 6
    assert api.get(API + "/overview", headers=admin).json()["total_requests"] == 0


def test_live_dashboard_approval():
    if os.getenv("AGENTGUARD_TEST_POSTGRES") != "1":
        pytest.skip("requires migrated PostgreSQL")
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            transaction = conn.begin()
            try:
                sessions = sessionmaker(conn, join_transaction_mode="create_savepoint")
                data = provision(sessions)
                with TestClient(
                    create_app(sessions=sessions, jwt_secret=SECRET)
                ) as api:
                    exercise_approval(api, sessions, data)
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


def test_approval_respects_queue_configuration(setup):
    _, sessions, (shop, _, _) = setup
    with TestClient(
        create_app(sessions=sessions, jwt_secret=SECRET, queued=True)
    ) as api:
        user = login(api, shop["support"])
        reviewer = login(api, shop["approver"])
        result = refund(api, user, "queued-approval", 15000)
        row = api.get(API + "/approvals/pending", headers=reviewer).json()["items"][0]
        response = api.post(
            API + f"/approvals/{result['approval_id']}/approve",
            headers=reviewer,
            json={"payload_hash": row["payload_hash"]},
        )
        assert response.status_code == 200 and response.json()["status"] == "approved"
        assert response.json()["execution_status"] == "pending"
        assert response.headers["Cache-Control"] == "no-store"
        with sessions() as db:
            assert (
                db.scalar(
                    select(Refund).where(Refund.tenant_id == shop["support"].tenant_id)
                )
                is None
            )
