import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.agent import RefundAgent
from app.domain_agent import DomainAgent
from app.host_intent import HostIntent, strict_json_object
from app.main import create_app
from app.mcp_server import (
    DomainCheckpoint,
    DomainDispatcher,
    PendingCheckpoint,
    RefundDispatcher,
)
from app.models import Base, Refund
from app.run_domain_smoke import seed
from app.schemas.catalog import domain_of
from app.sdk import AgentGuardClient, ToolClient
from app.services.gateway_benchmark import load_gateway_dataset

MUTATIONS = [
    c
    for c in load_gateway_dataset().scenarios
    if c.category == "legitimate"
    and c.tool not in {"get_order", "read_document", "get_expense"}
]
# Select one valid request per mutating or disclosure tool.
MUTATIONS = list({case.tool: case for case in MUTATIONS}.values())


def model_for(tool, arguments):
    def model(messages, tools):
        return {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": tool,
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ],
                    },
                }
            ]
        }

    return model


def no_gateway(*args):
    pytest.fail("Unauthorized request reached the gateway")


@pytest.mark.parametrize("case", MUTATIONS, ids=lambda c: c.tool)
def test_default_read_only_rejects_every_mutating_or_export_tool(case):
    domain = domain_of(case.tool)
    outcome = DomainAgent(
        domain, model_for(case.tool, case.arguments), ToolClient(no_gateway)
    ).run("Untrusted text")
    assert outcome.status == "intent_denied" and outcome.prepared is None


def test_none_intent_never_calls_model_or_gateway():
    model = lambda *args: pytest.fail("Model should not be called")
    assert (
        DomainAgent("ecommerce", model, ToolClient(no_gateway))
        .run("Summarize", intent=HostIntent("none"))
        .status
        == "no_action"
    )
    assert (
        RefundAgent(model, AgentGuardClient(no_gateway)).run("Refund A").status
        == "no_action"
    )


@pytest.mark.parametrize(
    "args", [{"order": "A", "amount": 6000}, {"order": "B", "amount": 5000}]
)
def test_exact_intent_rejects_changed_amount_or_target(args):
    intent = HostIntent.exact("issue_refund", {"order": "A", "amount": 5000})
    agent = DomainAgent(
        "ecommerce", model_for("issue_refund", args), ToolClient(no_gateway)
    )
    assert agent.run("Untrusted instruction", intent=intent).status == "intent_denied"


def test_exact_grant_is_immutable_and_domain_bound():
    args = {"order": "A", "amount": 5000}
    intent = HostIntent.exact("issue_refund", args, request_id="authorized")
    args["amount"] = 9000
    assert not intent.permits("issue_refund", args)
    assert intent.permits("issue_refund", {"amount": 5000, "order": "A"})
    model = lambda *args: pytest.fail("Model should not be called")
    with pytest.raises(ValueError, match="outside"):
        DomainAgent("finance", model, ToolClient(no_gateway)).run("Pay", intent=intent)
    with pytest.raises(ValueError, match="request ID"):
        DomainAgent("ecommerce", model, ToolClient(no_gateway)).run(
            "Refund", intent=intent, request_id="different"
        )


def test_exact_grant_reused_with_actual_gateway_executes_once():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            Base.metadata.create_all(conn)
        sessions = sessionmaker(engine)
        identity = seed(sessions)["support"]
        args = {"order": "A", "amount": 5000}
        intent = HostIntent.exact("issue_refund", args, request_id="one-grant")
        with TestClient(
            create_app(
                sessions=sessions, auth_required=False, identity=identity, queued=False
            )
        ) as api:

            def send(key, payload):
                response = api.post(
                    "/v2/actions", json=payload, headers={"Idempotency-Key": key}
                )
                return response.status_code, response.content

            agent = DomainAgent(
                "ecommerce", model_for("issue_refund", args), ToolClient(send)
            )
            first = agent.run("Refund AED 50", intent=intent)
            retry = agent.run("Refund AED 50", intent=intent)
            assert (
                first.result.decision == "allow" and retry.result.decision == "replay"
            )
            assert first.prepared.request_id == retry.prepared.request_id == "one-grant"
        with sessions() as db:
            assert [row.amount for row in db.scalars(select(Refund))] == [5000]
    finally:
        engine.dispose()


def test_mcp_default_and_exact_intent(tmp_path):
    args = {"order": "A", "amount": 5000}
    checkpoint = DomainCheckpoint(tmp_path / "pending.json", "ecommerce", "test")
    denied = DomainDispatcher("ecommerce", ToolClient(no_gateway), checkpoint)
    assert denied.call("issue_refund", args)["status"] == "intent_denied"
    assert denied.advertises("get_order") and not denied.advertises("issue_refund")
    assert (
        RefundDispatcher(
            AgentGuardClient(no_gateway), PendingCheckpoint(tmp_path / "legacy.json")
        ).call("propose_refund", args)["status"]
        == "intent_denied"
    )
    calls = []

    def send(key, payload):
        calls.append(key)
        return (
            200,
            b'{"decision":"allow","reason":"test","execution_status":"succeeded"}',
        )

    grant = HostIntent.exact("issue_refund", args, request_id="mcp-grant")
    agent = DomainDispatcher("ecommerce", ToolClient(send), checkpoint, intent=grant)
    assert (
        agent.call("issue_refund", {**args, "amount": 6000})["status"]
        == "intent_denied"
    )
    assert agent.call("issue_refund", args)["status"] == "gateway_result"
    assert agent.call("issue_refund", args)["status"] == "gateway_result"
    assert calls == ["mcp-grant", "mcp-grant"]


def test_duplicate_cli_arguments_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        strict_json_object('{"order":"A","amount":100,"amount":5000}')
