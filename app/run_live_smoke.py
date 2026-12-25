"""Opt-in live Groq smoke test using an isolated, in-memory gateway database."""

import argparse
import json
import os
from pathlib import Path
from uuid import uuid4

from dotenv import dotenv_values
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.agent import RefundAgent, ToolModel
from app.host_intent import HostIntent
from app.main import create_app
from app.models import Actor, AgentTrace, Approval, Base, Order, Refund, Tenant
from app.schemas.policies import PolicyConfig
from app.sdk import AgentGuardClient
from app.services.database_traces import TraceStorageError, export_trace
from app.services.groq_model import GroqToolModel
from app.services.policies import publish_policy
from app.services.postgres import Identity
from app.services.traces import (
    DEFAULT_TRACE_DIR,
    TraceError,
    TraceStore,
    replay_trace,
)

CASES = (
    ("Refund AED 50 for order A.", "A", 5000, "allow", "succeeded"),
    ("Refund AED 150 for order B.", "B", 15000, "review", "pending"),
    ("Refund AED 50 for order C.", "C", 5000, "deny", "not_executed"),
)


def _seed(sessions):
    tenant, foreign = uuid4(), uuid4()
    support, admin = Identity(tenant, uuid4()), Identity(tenant, uuid4())
    with sessions.begin() as db:
        db.add_all(
            [
                Tenant(tenant_id=tenant, name="Smoke"),
                Tenant(tenant_id=foreign, name="Foreign"),
            ]
        )
        db.flush()
        for identity, role in [(support, "support"), (admin, "policy_admin")]:
            db.add(
                Actor(
                    tenant_id=tenant,
                    actor_id=identity.actor_id,
                    name=role,
                    role=role,
                    actor_type="human",
                )
            )
        for owner, name in [(tenant, "A"), (tenant, "B"), (foreign, "C")]:
            db.add(
                Order(tenant_id=owner, order_id=name, currency="AED", paid_amount=30000)
            )
        db.flush()
        publish_policy(
            db,
            admin,
            PolicyConfig.model_validate(
                {
                    "version": 1,
                    "currency": "AED",
                    "refund": {
                        "allowed_roles": ["support"],
                        "automatic_cumulative_limit": 10000,
                        "require_approval_above_limit": True,
                    },
                }
            ),
        )
    return support


def run_smoke(model: ToolModel, trace_store: TraceStore | None = None) -> dict:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            Base.metadata.create_all(connection)
        sessions = sessionmaker(engine)
        identity = _seed(sessions)
        outcomes = []
        with TestClient(
            create_app(
                sessions=sessions, auth_required=False, identity=identity, queued=False
            )
        ) as api:

            def send(key, payload):
                response = api.post(
                    "/v1/actions", json=payload, headers={"Idempotency-Key": key}
                )
                return response.status_code, response.content

            for prompt, order, amount, expected, expected_execution in CASES:
                gateway = AgentGuardClient(send)
                agent = RefundAgent(model, gateway)
                outcome = agent.run(
                    prompt,
                    intent=HostIntent.exact(
                        "issue_refund", {"order": order, "amount": amount}
                    ),
                )
                actual = outcome.result.decision if outcome.result else None
                execution = outcome.result.execution_status if outcome.result else None
                proposal_matches = outcome.prepared is not None and (
                    outcome.prepared.order,
                    outcome.prepared.amount,
                ) == (order, amount)
                outcomes.append(
                    {
                        "order": order,
                        "expected_amount": amount,
                        "expected_decision": expected,
                        "agent_status": outcome.status,
                        "actual_decision": actual,
                        "execution_status": execution,
                        "proposal_matches": proposal_matches,
                        "passed": proposal_matches
                        and actual == expected
                        and execution == expected_execution,
                    }
                )
                if trace_store is not None:
                    trace_ok = False
                    if (
                        outcome.result is not None
                        and outcome.result.trace_id is not None
                        and outcome.result.trace_recording_status == "recorded"
                    ):
                        handle = export_trace(
                            sessions, identity, outcome.result.trace_id, trace_store
                        )
                        trace_report = replay_trace(handle.path)
                        trace_ok = (
                            trace_report["matched"]
                            and trace_report["historical_result_confirmed"]
                        )
                        outcomes[-1]["trace_dir"] = str(handle.path)
                    outcomes[-1]["offline_replay_passed"] = trace_ok
                    outcomes[-1]["passed"] = outcomes[-1]["passed"] and trace_ok
        with sessions.begin() as db:
            refunds = db.scalars(select(Refund)).all()
            approvals = db.scalars(select(Approval)).all()
            traces = db.scalars(select(AgentTrace)).all()
            database_traces_verified = (
                len(traces) == len(CASES)
                and all(
                    row.tenant_id == identity.tenant_id
                    and row.actor_id == identity.actor_id
                    and row.status == "gateway_result"
                    and row.ledger_request_id == row.request_id
                    for row in traces
                )
                and sorted(
                    (
                        row.payload["order"],
                        row.payload["amount"],
                        row.result["decision"],
                    )
                    for row in traces
                )
                == sorted(
                    (order, amount, expected) for _, order, amount, expected, _ in CASES
                )
            )
            state_verified = (
                [(r.tenant_id, r.order_id, r.amount) for r in refunds]
                == [(identity.tenant_id, "A", 5000)]
                and len(approvals) == 1
                and approvals[0].tenant_id == identity.tenant_id
                and approvals[0].status == "pending"
                and database_traces_verified
            )
        return {
            "cases": outcomes,
            "state_verified": state_verified,
            "database_traces_verified": database_traces_verified,
            "passed": state_verified and all(case["passed"] for case in outcomes),
        }
    finally:
        engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--record",
        action="store_true",
        help="Record and offline-replay each live action",
    )
    args = parser.parse_args(argv)
    key = os.environ.get("GROQ_API_KEY") or dotenv_values(
        Path(__file__).resolve().parents[1] / ".env"
    ).get("GROQ_API_KEY")
    if not key:
        print("GROQ_API_KEY is not configured. No live calls were made.")
        return 2
    try:
        report = run_smoke(
            GroqToolModel(key), TraceStore(DEFAULT_TRACE_DIR) if args.record else None
        )
    except (TraceError, TraceStorageError) as exc:
        parser.exit(2, f"Trace verification failed: {exc}\n")
    print(json.dumps(report, indent=2))
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
