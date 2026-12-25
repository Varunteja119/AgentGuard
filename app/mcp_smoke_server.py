"""Test-only MCP server backed by a fresh, isolated, simulated gateway."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.host_intent import HostIntent
from app.main import create_app
from app.mcp_server import PendingCheckpoint, RefundDispatcher, serve_stdio
from app.models import Base
from app.run_live_smoke import CASES, _seed
from app.sdk import AgentGuardClient


def main():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            Base.metadata.create_all(connection)
        sessions = sessionmaker(engine)
        identity = _seed(sessions)
        with (
            TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as directory,
            TestClient(
                create_app(
                    sessions=sessions,
                    auth_required=False,
                    identity=identity,
                    queued=False,
                )
            ) as api,
        ):

            def send(key, payload):
                response = api.post(
                    "/v1/actions", json=payload, headers={"Idempotency-Key": key}
                )
                return response.status_code, response.content

            grants = [
                (
                    {"order": order, "amount": amount},
                    HostIntent.exact(
                        "issue_refund", {"order": order, "amount": amount}
                    ),
                )
                for _, order, amount, _, _ in CASES
            ]

            class SmokeDispatcher(RefundDispatcher):
                def advertises(self, tool):
                    return tool == "issue_refund"

                def intent_for(self, tool, arguments):
                    return next(
                        (grant for params, grant in grants if arguments == params),
                        HostIntent("none"),
                    )

            dispatcher = SmokeDispatcher(
                AgentGuardClient(send),
                PendingCheckpoint(Path(directory) / "pending.json"),
            )
            asyncio.run(serve_stdio(dispatcher))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
