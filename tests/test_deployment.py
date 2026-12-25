from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from app.database import database_url, session_factory
from app.main import create_app
from app.seed_demo import DEMO_APPROVER, DEMO_POLICY_ADMIN
from app.serve import demo_settings, expected_heads

ROOT = Path(__file__).resolve().parents[1]


def test_managed_url(monkeypatch, tmp_path):
    monkeypatch.setattr("app.database.ENV_FILE", tmp_path / ".env")
    monkeypatch.setenv(
        "AGENTGUARD_DATABASE_URL",
        "postgresql://example:fake%40password@db.example.test/mydb?channel_binding=require",
    )
    url = database_url()
    assert url.drivername == "postgresql+psycopg"
    assert url.password == "fake@password"
    assert url.host == "db.example.test" and url.database == "mydb"
    assert url.query == {"sslmode": "require", "channel_binding": "require"}
    assert "fake" not in str(url)


@pytest.mark.parametrize(
    "url",
    [
        "sqlite:///db",
        "not a url",
        "postgresql://user:pass@db-pooler.example.test/mydb",
        "postgresql://user:pass@db.example.test/mydb?sslmode=disable",
    ],
)
def test_reject_non_direct_postgres_url(monkeypatch, url):
    monkeypatch.setenv("AGENTGUARD_DATABASE_URL", url)
    with pytest.raises(ValueError, match="PostgreSQL|DATABASE_URL"):
        database_url()


def test_container_database_host(monkeypatch, tmp_path):
    monkeypatch.setattr("app.database.ENV_FILE", tmp_path / ".env")
    monkeypatch.delenv("AGENTGUARD_DATABASE_URL", raising=False)
    monkeypatch.setenv("AGENTGUARD_DB_HOST", "db")
    monkeypatch.setenv("AGENTGUARD_DB_PORT", "5432")
    monkeypatch.setenv("AGENTGUARD_DB_PASSWORD", "example")
    url = database_url()
    assert (url.host, url.port, url.database) == ("db", 5432, "agentguard")


def test_demo_provisioning_requires_explicit_opt_in():
    assert demo_settings({"AGENTGUARD_DEMO_ADMIN_PASSWORD": "dummy-demo-admin"}) == {}
    with pytest.raises(ValueError, match="admin"):
        demo_settings({"AGENTGUARD_BOOTSTRAP_DEMO": "1"})
    settings = {
        "AGENTGUARD_BOOTSTRAP_DEMO": "1",
        "AGENTGUARD_DEMO_ADMIN_PASSWORD": "dummy-demo-admin",
        "AGENTGUARD_DEMO_APPROVER_PASSWORD": "dummy-demo-approver",
    }
    assert set(demo_settings(settings)) == {DEMO_POLICY_ADMIN, DEMO_APPROVER}
    settings["AGENTGUARD_DEMO_APPROVER_PASSWORD"] = settings[
        "AGENTGUARD_DEMO_ADMIN_PASSWORD"
    ]
    with pytest.raises(ValueError, match="distinct"):
        demo_settings(settings)


def test_readiness_requires_migrated_database():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    try:
        with TestClient(
            create_app(sessions=session_factory(engine), jwt_secret="x" * 32)
        ) as client:
            assert client.get("/health").status_code == 200
            assert client.get("/ready").status_code == 503
            with engine.begin() as db:
                db.execute(
                    text("CREATE TABLE alembic_version (version_num VARCHAR(32))")
                )
                db.execute(text("INSERT INTO alembic_version VALUES ('outdated')"))
            assert client.get("/ready").json() == {"status": "unavailable"}
            with engine.begin() as db:
                db.execute(text("DELETE FROM alembic_version"))
                for head in expected_heads():
                    db.execute(
                        text("INSERT INTO alembic_version VALUES (:head)"),
                        {"head": head},
                    )
            response = client.get("/ready")
            assert response.status_code == 200 and response.json() == {
                "status": "ready"
            }
            assert response.headers["Cache-Control"] == "no-store"
    finally:
        engine.dispose()


def test_deployment_configuration():
    compose = yaml.safe_load((ROOT / "compose.deploy.yaml").read_text())
    assert "ports" not in compose["services"]["db"]
    api = compose["services"]["api"]
    assert api["read_only"] and api["cap_drop"] == ["ALL"]
    assert "AGENTGUARD_BOOTSTRAP_DEMO" not in api["environment"]
    render = yaml.safe_load((ROOT / "render.yaml").read_text())["services"][0]
    assert render["plan"] == "free" and render["autoDeployTrigger"] == "checksPass"
    assert render["healthCheckPath"] == "/ready"
    env = {item["key"]: item for item in render["envVars"]}
    assert env["AGENTGUARD_DATABASE_URL"]["sync"] is False
    assert env["AGENTGUARD_JWT_SECRET"]["generateValue"] is True
    assert env["AGENTGUARD_DEMO_ADMIN_PASSWORD"]["sync"] is False
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "USER 10001:10001" in dockerfile
    assert "COPY . ." not in dockerfile
    assert "uv sync --locked --no-dev" in dockerfile
