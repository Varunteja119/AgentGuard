import asyncio
import json
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import create_db_engine
from app.domain_agent import DomainAgent
from app.main import create_app
from app.mcp_server import DomainCheckpoint, DomainDispatcher
from app.models import ActionLedger, AgentTrace, Base, CorporateResource
from app.run_domain_smoke import CASES, run_cases, run_smoke, seed
from app.schemas.tools import ToolProposal
from app.sdk import GatewayCallError, ToolClient
from app.services.database_traces import TraceStorageError, export_trace
from app.services.groq_model import ModelCallError
from app.services.tool_registry import dispatch_tool
from app.services.traces import RecordingToolClient, TraceStore, replay_trace


def completion(tool, args):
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
                                "arguments": args
                                if isinstance(args, str)
                                else json.dumps(args),
                            },
                        }
                    ],
                },
            }
        ]
    }


def model(messages, tools):
    case = next(case for case in CASES if case[2] == messages[-1]["content"])
    assert {tool["function"]["name"] for tool in tools} == {case[3]}
    return completion(case[3], case[4])


@pytest.fixture
def sessions():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        Base.metadata.create_all(conn)
    try:
        yield sessionmaker(engine)
    finally:
        engine.dispose()


def test_all_domain_tools_record_replay_and_state(tmp_path):
    report = run_smoke(model, TraceStore(tmp_path))
    assert report["passed"], report
    assert len(report["cases"]) == 13


def test_finance_only_live_smoke_path(tmp_path):
    report = run_smoke(model, TraceStore(tmp_path), only_domain="finance")
    assert report["passed"], report
    assert report["expected_cases"] == report["completed_cases"] == 4
    assert {case["domain"] for case in report["cases"]} == {"finance"}


def test_rate_limit_diagnostics_stop_further_calls(tmp_path):
    def limited(*args):
        raise ModelCallError("rate limited", http_status=429)

    report = run_smoke(limited, TraceStore(tmp_path), only_domain="finance")
    assert not report["passed"] and report["completed_cases"] == 1
    case = report["cases"][0]
    assert case["agent_status"] == "model_error" and case["model_http_status"] == 429
    assert not report["database_traces_verified"]


@pytest.mark.parametrize(
    "domain,tool,args",
    [
        ("ecommerce", "process_payment", {}),
        ("finance", "send_email", {}),
        ("communication", "get_order", {"order": "A"}),
        ("communication", "read_document", '{"document":"D","document":"X"}'),
        ("ecommerce", "issue_refund", {"order": "A", "amount": True}),
        ("finance", "get_expense", {"expense": "F", "actor_id": "spoof"}),
    ],
)
def test_domain_agent_rejects_injection(domain, tool, args):
    gateway = ToolClient(lambda *args: pytest.fail("submitted"))
    assert (
        DomainAgent(domain, lambda *args_: completion(tool, args), gateway)
        .run("test")
        .status
        == "invalid_proposal"
    )


def test_prepared_arguments_are_immutable_and_recovery_bound(tmp_path):
    calls = []

    def send(key, payload):
        calls.append((key, payload))
        if len(calls) == 1:
            raise TimeoutError()
        return (
            200,
            b'{"decision":"deny","reason":"test","execution_status":"not_executed"}',
        )

    client = ToolClient(send)
    prepared = client.prepare_tool("get_order", {"order": "A"})
    args = prepared.arguments
    args["order"] = "B"
    assert prepared.arguments == {"order": "A"}
    path = tmp_path / "pending.json"
    one = DomainDispatcher(
        "ecommerce", client, DomainCheckpoint(path, "ecommerce", "identity-one")
    )
    result = one.call("get_order", {"order": "A"})
    assert result["recovery_required"]
    wrong = DomainDispatcher(
        "ecommerce", client, DomainCheckpoint(path, "ecommerce", "identity-two")
    )
    assert wrong.recover()["status"] == "recovery_required"
    assert one.call("get_order", {"order": "B"})["status"] == "recovery_required"
    assert one.recover()["status"] == "gateway_result"
    assert calls[0] == calls[1] and not path.exists()


def test_sdk_invalid_success_preserves_original_key():
    client = ToolClient(
        lambda *args: (
            200,
            b'{"decision":"allow","reason":"test","execution_status":"succeeded"}',
        )
    )
    prepared = client.prepare_tool("get_order", {"order": "A"})
    with pytest.raises(GatewayCallError) as error:
        client.submit(prepared)
    assert error.value.request_id == prepared.request_id


def test_generic_recording_preserves_unconfirmed(tmp_path):
    def timeout(*args):
        raise TimeoutError()

    client = RecordingToolClient(ToolClient(timeout), TraceStore(tmp_path))
    with pytest.raises(GatewayCallError):
        client.submit(client.prepare_tool("read_document", {"document": "D"}))
    report = replay_trace(client.last_trace.path)
    assert report["matched"] and not report["historical_result_confirmed"]


def test_wrong_identity_header_blocks_submission(sessions):
    identity = seed(sessions)["support"]
    with TestClient(
        create_app(sessions=sessions, auth_required=False, identity=identity)
    ) as api:
        response = api.post(
            "/v2/actions",
            json={"tool": "get_order", "arguments": {"order": "A"}},
            headers={
                "Idempotency-Key": "one",
                "X-AgentGuard-Tenant": str(identity.tenant_id),
                "X-AgentGuard-Actor": str(uuid4()),
            },
        )
        assert response.status_code == 409
    with sessions.begin() as db:
        assert db.scalar(select(ActionLedger)) is None
        assert db.scalar(select(AgentTrace)) is None


def test_generic_trace_export_blocks_foreign_and_revoked_access(sessions, tmp_path):
    identities = seed(sessions)
    identity = identities["support"]
    result = dispatch_tool(
        sessions,
        identity,
        "read",
        ToolProposal(tool="read_document", arguments={"document": "D"}),
    )
    assert result.trace_recording_status == "recorded"
    with pytest.raises(TraceStorageError):
        export_trace(
            sessions,
            identities["finance_controller"],
            result.trace_id,
            TraceStore(tmp_path),
        )
    with sessions.begin() as db:
        db.get(CorporateResource, (identity.tenant_id, "D")).allowed_roles = ["manager"]
    with pytest.raises(TraceStorageError):
        export_trace(sessions, identity, result.trace_id, TraceStore(tmp_path))


def test_generic_mcp_protocol_roundtrip():
    pytest.importorskip("mcp")
    from app.run_domain_mcp_smoke import run_smoke

    report = asyncio.run(asyncio.wait_for(run_smoke(), timeout=90))
    assert report["passed"], report


@pytest.mark.skipif(
    os.getenv("AGENTGUARD_TEST_POSTGRES") != "1", reason="requires migrated PostgreSQL"
)
def test_live_all_domain_traces_and_state(tmp_path):
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            tx = conn.begin()
            try:
                report = run_cases(
                    sessionmaker(conn, join_transaction_mode="create_savepoint"),
                    model,
                    TraceStore(tmp_path),
                    use_http=False,
                )
                assert report["passed"], report
            finally:
                tx.rollback()
    finally:
        engine.dispose()
