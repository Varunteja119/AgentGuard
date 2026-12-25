"""PostgreSQL connection setup. Importing this module opens no connections."""

import os
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import URL, create_engine, text
from sqlalchemy.orm import sessionmaker

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def database_url() -> URL:
    settings = {**dotenv_values(ENV_FILE, interpolate=False), **os.environ}
    password = settings.get("AGENTGUARD_DB_PASSWORD")
    if not password:
        raise ValueError("AGENTGUARD_DB_PASSWORD is required")
    return URL.create(
        "postgresql+psycopg",
        username="agentguard_admin",
        password=password,
        host="127.0.0.1",
        port=int(settings.get("AGENTGUARD_DB_PORT", "5433")),
        database="agentguard",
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
