"""Container startup: validate settings, serialize migrations, then serve."""

import os
import sys
from functools import lru_cache
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text

from app.database import create_db_engine, session_factory
from app.models import PasswordCredential
from app.seed_demo import DEMO_APPROVER, DEMO_POLICY_ADMIN
from app.seed_demo import main as seed_demo
from app.services.auth import set_password, validate_secret
from app.services.postgres import DEMO

ROOT = Path(__file__).resolve().parents[1]
MIGRATION_LOCK = 5386021777601
DEMO_PASSWORDS = {
    "AGENTGUARD_DEMO_ADMIN_PASSWORD": DEMO_POLICY_ADMIN,
    "AGENTGUARD_DEMO_SUPPORT_PASSWORD": DEMO,
    "AGENTGUARD_DEMO_APPROVER_PASSWORD": DEMO_APPROVER,
}


def migration_config():
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return config


@lru_cache(maxsize=1)
def expected_heads():
    return frozenset(ScriptDirectory.from_config(migration_config()).get_heads())


def demo_settings(env):
    if env.get("AGENTGUARD_BOOTSTRAP_DEMO") != "1":
        return {}
    passwords = {
        identity: env[name]
        for name, identity in DEMO_PASSWORDS.items()
        if env.get(name)
    }
    if DEMO_POLICY_ADMIN not in passwords:
        raise ValueError("Demo bootstrap requires an admin password")
    if any(not 12 <= len(value) <= 256 for value in passwords.values()):
        raise ValueError("Demo passwords must contain 12-256 characters")
    if len(set(passwords.values())) != len(passwords):
        raise ValueError("Demo roles must have distinct passwords")
    return passwords


def provision_demo(sessions, passwords):
    if not passwords:
        return
    seed_demo()
    with sessions.begin() as db:
        for identity, password in passwords.items():
            if (
                db.get(PasswordCredential, (identity.tenant_id, identity.actor_id))
                is None
            ):
                set_password(db, identity, password)


def prepare_database(passwords):
    engine = create_db_engine()
    try:
        with engine.connect() as connection:
            connection.execute(
                text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATION_LOCK}
            )
            connection.commit()
            try:
                config = migration_config()
                config.attributes["connection"] = connection
                command.upgrade(config, "head")
                provision_demo(session_factory(engine), passwords)
            finally:
                connection.rollback()
                connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK}
                )
                connection.commit()
    finally:
        engine.dispose()


def main():
    validate_secret(os.environ.get("AGENTGUARD_JWT_SECRET"))
    if os.environ.get("AGENTGUARD_QUEUE_EXECUTION") == "1":
        raise ValueError(
            "Hosted demo requires synchronous execution; no worker is configured"
        )
    passwords = demo_settings(os.environ)
    port = int(os.environ.get("PORT", "8000"))
    if not 1 <= port <= 65535:
        raise ValueError("PORT must be in 1-65535")
    prepare_database(passwords)
    os.execv(
        sys.executable,
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "0.0.0.0",
            "--port",
            str(port),
            "--workers",
            "1",
            "--no-proxy-headers",
            "--no-access-log",
            "--limit-concurrency",
            "12",
        ],
    )


if __name__ == "__main__":
    main()
