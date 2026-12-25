from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.main import create_app
from app.models import (
    ActionLedger,
    Actor,
    ApiCredential,
    Base,
    PasswordCredential,
    Tenant,
)
from app.run_domain_smoke import seed
from app.services.auth import (
    AuthError,
    digest,
    issue_api_key,
    revoke_api_key,
    set_password,
)
from app.services.postgres import Identity

SECRET = "test-secret-only-" * 3
PASSWORD = "example password 2026"


@pytest.fixture
def fixture():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        Base.metadata.create_all(conn)
    sessions = sessionmaker(engine)
    identities = seed(sessions)
    human = identities["support"]
    agent = Identity(human.tenant_id, uuid4())
    other = Identity(uuid4(), uuid4())
    with sessions.begin() as db:
        db.add(Tenant(tenant_id=other.tenant_id, name="Other tenant"))
        db.flush()
        db.add_all(
            [
                Actor(
                    tenant_id=i.tenant_id,
                    actor_id=i.actor_id,
                    name="Agent",
                    actor_type="agent",
                    role="support",
                )
                for i in (agent, other)
            ]
        )
        db.flush()
        key = issue_api_key(db, agent)
        other_key = issue_api_key(db, other)
        set_password(db, human, PASSWORD)
        set_password(db, identities["policy_admin"], PASSWORD)
    try:
        with TestClient(create_app(sessions=sessions, jwt_secret=SECRET)) as client:
            yield client, sessions, identities, agent, key, other, other_key
    finally:
        engine.dispose()


def headers(key):
    return {"Authorization": f"Bearer {key}", "Idempotency-Key": "auth-test"}


def submit(api, key, **extra):
    return api.post(
        "/v2/actions",
        headers=headers(key) | extra,
        json={"tool": "get_order", "arguments": {"order": "A"}},
    )


def sign_in(api, who, password=PASSWORD):
    return api.post(
        "/auth/login",
        json={
            "tenant_id": str(who.tenant_id),
            "actor_id": str(who.actor_id),
            "password": password,
        },
    )


def test_api_key_identity_and_tenant_isolation(fixture):
    api, sessions, _, agent, key, other, other_key = fixture
    response = api.get("/auth/me", headers=headers(key))
    assert response.json() == {
        "tenant_id": str(agent.tenant_id),
        "actor_id": str(agent.actor_id),
        "actor_type": "agent",
        "role": "support",
        "method": "api_key",
    }
    assert submit(api, key).json()["decision"] == "allow"
    assert submit(api, other_key).json()["decision"] == "deny"
    assert (
        submit(
            api,
            key,
            **{
                "X-AgentGuard-Tenant": str(other.tenant_id),
                "X-AgentGuard-Actor": str(other.actor_id),
            },
        ).status_code
        == 409
    )
    assert (
        submit(api, key, **{"X-AgentGuard-Tenant": str(agent.tenant_id)}).status_code
        == 409
    )
    with sessions() as db:
        stored = db.get(ApiCredential, digest(key))
        assert stored.key_hash != key
        assert db.scalar(select(func.count()).select_from(ActionLedger)) == 2


@pytest.mark.parametrize(
    "path", ["/v1/actions", "/v2/actions", "/v2/tools", "/auth/me"]
)
def test_missing_and_invalid_credentials(fixture, path):
    api, sessions, _, _, _, _, _ = fixture
    if path.endswith("actions"):
        data = (
            {"tool": "refund", "order": "A", "amount": 100}
            if path.startswith("/v1")
            else {"tool": "get_order", "arguments": {"order": "A"}}
        )
        assert (
            api.post(
                path, json=data, headers={"Idempotency-Key": "missing"}
            ).status_code
            == 401
        )
        assert api.post(path, json=data, headers=headers("invalid")).status_code == 401
    else:
        assert api.get(path).status_code == 401
        assert api.get(path, headers=headers("invalid")).status_code == 401
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(ActionLedger)) == 0


def test_human_login_role_and_reset(fixture):
    api, sessions, identities, _, _, _, _ = fixture
    human = identities["support"]
    admin = identities["policy_admin"]
    assert sign_in(api, human, "wrong password").status_code == 401
    logged = sign_in(api, human)
    assert logged.status_code == 200 and logged.headers["Cache-Control"] == "no-store"
    token = logged.json()["access_token"]
    assert api.get("/auth/me", headers=headers(token)).json()["method"] == "jwt"
    assert submit(api, token).json()["decision"] == "allow"
    admin_token = sign_in(api, admin).json()["access_token"]
    assert submit(api, admin_token).json()["decision"] == "deny"
    with sessions.begin() as db:
        stored = db.get(PasswordCredential, (human.tenant_id, human.actor_id))
        assert PASSWORD not in stored.password_hash
        set_password(db, human, "new password 2026")
    assert api.get("/auth/me", headers=headers(token)).status_code == 401
    assert sign_in(api, human).status_code == 401
    assert sign_in(api, human, "new password 2026").status_code == 200


@pytest.mark.parametrize("change", ["revoke", "expire", "actor", "tenant", "role"])
def test_api_key_lifecycle(fixture, change):
    api, sessions, _, agent, key, _, _ = fixture
    with sessions.begin() as db:
        if change == "revoke":
            revoke_api_key(db, agent, digest(key))
        elif change == "expire":
            db.get(ApiCredential, digest(key)).expires_at = datetime.now(
                UTC
            ) - timedelta(seconds=1)
        elif change == "actor":
            db.get(Actor, (agent.tenant_id, agent.actor_id)).is_active = False
        elif change == "tenant":
            db.get(Tenant, agent.tenant_id).is_active = False
        else:
            db.get(Actor, (agent.tenant_id, agent.actor_id)).role = "policy_admin"
    if change == "role":
        assert submit(api, key).json()["decision"] == "deny"
    else:
        assert submit(api, key).status_code == 401


@pytest.mark.parametrize(
    "mutation", ["expired", "audience", "issuer", "signature", "tenant", "missing"]
)
def test_invalid_jwt(fixture, mutation):
    api, _, identities, _, _, _, _ = fixture
    token = sign_in(api, identities["support"]).json()["access_token"]
    claims = jwt.decode(token, SECRET, algorithms=["HS256"], audience="agentguard-api")
    secret = SECRET
    if mutation == "expired":
        claims["exp"] = datetime.now(UTC) - timedelta(seconds=1)
    elif mutation == "audience":
        claims["aud"] = "other"
    elif mutation == "issuer":
        claims["iss"] = "other"
    elif mutation == "signature":
        secret = "different-secret-" * 3
    elif mutation == "tenant":
        claims["tenant"] = str(uuid4())
    else:
        del claims["ver"]
    assert (
        api.get(
            "/auth/me", headers=headers(jwt.encode(claims, secret, algorithm="HS256"))
        ).status_code
        == 401
    )


def test_credential_type_and_cross_tenant_revoke(fixture):
    _, sessions, identities, agent, key, other, _ = fixture
    with sessions.begin() as db:
        with pytest.raises(AuthError):
            issue_api_key(db, identities["support"])
        with pytest.raises(AuthError):
            set_password(db, agent, PASSWORD)
        with pytest.raises(AuthError):
            revoke_api_key(db, other, digest(key))


def test_secure_defaults_and_sdk_key(monkeypatch):
    from app.sdk import LoopbackToolTransport, LoopbackTransport

    with pytest.raises(ValueError):
        create_app(auth_required=False)
    monkeypatch.setenv("AGENTGUARD_API_KEY", "test-secret-key")
    for transport in (LoopbackTransport(), LoopbackToolTransport()):
        assert transport.auth_headers() == {"Authorization": "Bearer test-secret-key"}
        assert "test-secret-key" not in repr(transport)


def test_migration_sql():
    from io import StringIO

    from alembic import command
    from alembic.config import Config

    output = StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), "0009:0010", sql=True)
    sql = output.getvalue()
    assert (
        "CREATE TABLE api_credentials" in sql
        and "CREATE TABLE password_credentials" in sql
    )
    assert "FOREIGN KEY(tenant_id, actor_id) REFERENCES actors" in sql


def test_authenticated_v1_and_public_health(fixture):
    api, _, _, _, key, _, _ = fixture
    assert api.get("/health").status_code == 200
    data = {"tool": "refund", "order": "A", "amount": 100}
    result = api.post("/v1/actions", headers=headers(key), json=data)
    assert result.status_code == 200 and result.json()["decision"] == "allow"
    assert (
        api.post("/v1/actions", headers=headers(key), json=data).json()["decision"]
        == "replay"
    )


def test_live_postgres_credentials():
    import os

    from app.database import create_db_engine

    if os.getenv("AGENTGUARD_TEST_POSTGRES") != "1":
        pytest.skip("requires migrated PostgreSQL")
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            transaction = conn.begin()
            try:
                sessions = sessionmaker(conn, join_transaction_mode="create_savepoint")
                identities = seed(sessions)
                human = identities["support"]
                agent = Identity(human.tenant_id, uuid4())
                with sessions.begin() as db:
                    db.add(
                        Actor(
                            tenant_id=agent.tenant_id,
                            actor_id=agent.actor_id,
                            name="Agent",
                            actor_type="agent",
                            role="support",
                        )
                    )
                    db.flush()
                    key = issue_api_key(db, agent)
                    set_password(db, human, PASSWORD)
                with TestClient(
                    create_app(sessions=sessions, jwt_secret=SECRET)
                ) as api:
                    assert submit(api, key).json()["decision"] == "allow"
                    token = sign_in(api, human).json()["access_token"]
                    assert (
                        api.get("/auth/me", headers=headers(token)).json()["role"]
                        == "support"
                    )
                    with sessions.begin() as db:
                        revoke_api_key(db, agent, digest(key))
                    assert submit(api, key).status_code == 401
            finally:
                transaction.rollback()
    finally:
        engine.dispose()
