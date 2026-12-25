"""Test-only local MCP fixture; its human reviews are simulated by trusted test code."""

import argparse
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.host_intent import HostIntent
from app.main import create_app
from app.mcp_server import DomainCheckpoint, DomainDispatcher, serve_stdio
from app.models import Base
from app.run_domain_smoke import CASES, approve_review, seed
from app.schemas.tools import ToolProposal
from app.sdk import ToolClient
from app.services.tool_registry import dispatch_tool


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("domain")
    parser.add_argument("profile")
    args = parser.parse_args()
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            Base.metadata.create_all(connection)
        sessions = sessionmaker(engine)
        identities = seed(sessions)
        identity, reviewer = identities[args.profile], identities["approver"]
        if args.profile == "finance_controller":
            submit = next(case for case in CASES if case[3] == "submit_expense")
            dispatch_tool(
                sessions,
                identities["finance_submitter"],
                "fixture-expense",
                ToolProposal(tool=submit[3], arguments=submit[4]),
            )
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
                    "/v2/actions", json=payload, headers={"Idempotency-Key": key}
                )
                return response.status_code, response.content

            # Synthetic trusted operator preauthorizes only the known test calls.
            grants = [
                (tool, parameters, HostIntent.exact(tool, parameters))
                for domain, profile, _, tool, parameters, _ in CASES
                if domain == args.domain and profile == args.profile
            ]

            class SmokeDispatcher(DomainDispatcher):
                def advertises(self, tool):
                    return True  # Stdio catalog test only; production filters by grant.

                def intent_for(self, tool, arguments):
                    return next(
                        (
                            grant
                            for name, params, grant in grants
                            if tool == name and arguments == params
                        ),
                        HostIntent("none"),
                    )

                def call(self, name, arguments):
                    result = super().call(name, arguments)
                    expected_review = any(
                        domain == args.domain
                        and profile == args.profile
                        and name == tool
                        and arguments == expected_args
                        and expected == "review"
                        for domain, profile, _, tool, expected_args, expected in CASES
                    )
                    if (
                        expected_review
                        and result.get("result", {}).get("decision") == "review"
                    ):
                        # Only this isolated test fixture simulates the independent human.
                        result["fixture_review_executed"] = approve_review(
                            sessions, reviewer, UUID(result["result"]["approval_id"])
                        )
                    return result

            dispatcher = SmokeDispatcher(
                args.domain,
                ToolClient(send),
                DomainCheckpoint(
                    Path(directory) / "pending.json", args.domain, "synthetic-test"
                ),
            )
            asyncio.run(serve_stdio(dispatcher))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
