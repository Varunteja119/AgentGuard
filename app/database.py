"""PostgreSQL connection setup. Importing this module opens no connections."""

import os
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import URL, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import sessionmaker

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def database_url() -> URL:
    settings = {**dotenv_values(ENV_FILE, interpolate=False), **os.environ}
    raw_url = settings.get("AGENTGUARD_DATABASE_URL")
    if raw_url:
        try:
            url = make_url(raw_url)
        except (ArgumentError, ValueError):
            raise ValueError("Invalid AGENTGUARD_DATABASE_URL") from None
        if url.drivername not in (
            "postgres",
            "postgresql",
            "postgresql+psycopg",
        ) or not all((url.host, url.username, url.password, url.database)):
            raise ValueError("AGENTGUARD_DATABASE_URL must be a PostgreSQL URL")
        if "-pooler." in url.host:
            raise ValueError("Use a direct PostgreSQL URL, not the pooled endpoint")
        if url.query.get("sslmode", "require") not in (
            "require",
            "verify-ca",
            "verify-full",
        ):
            raise ValueError("Managed PostgreSQL URL requires TLS")
        return url.set(drivername="postgresql+psycopg").update_query_dict(
            {"sslmode": url.query.get("sslmode", "require")}
        )
    password = settings.get("AGENTGUARD_DB_PASSWORD")
    if not password:
        raise ValueError("AGENTGUARD_DB_PASSWORD is required")
    return URL.create(
        "postgresql+psycopg",
        username=settings.get("AGENTGUARD_DB_USER", "agentguard_admin"),
        password=password,
        host=settings.get("AGENTGUARD_DB_HOST", "127.0.0.1"),
        port=int(settings.get("AGENTGUARD_DB_PORT", "5433")),
        database=settings.get("AGENTGUARD_DB_NAME", "agentguard"),
    )


def create_db_engine():
    return create_engine(
        database_url(),
        pool_pre_ping=True,
        connect_args={"connect_timeout": 5},
        hide_parameters=True,
    )


def session_factory(engine):
    """Use factory.begin() for commit on success and rollback on error."""
    return sessionmaker(bind=engine, expire_on_commit=False)


def check_connection():
    engine = create_db_engine()
    try:
        with session_factory(engine).begin() as session:
            name, version = session.execute(
                text("SELECT current_database(), current_setting('server_version')")
            ).one()
            print(f"Connected to {name} on PostgreSQL {version}")
    finally:
        engine.dispose()


if __name__ == "__main__":
    check_connection()
