import asyncio
import json

import pytest

from app.host_intent import HostIntent
from app.mcp_server import TOOL_NAME, PendingCheckpoint, RefundDispatcher
from app.sdk import AgentGuardClient

VALID = {"order": "A", "amount": 5000}


def grant():
    return HostIntent.exact("issue_refund", VALID)


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("approve_refund", VALID),
        (TOOL_NAME, {**VALID, "tenant_id": "foreign"}),
        (TOOL_NAME, {**VALID, "role": "admin"}),
        (TOOL_NAME, {**VALID, "request_id": "spoof"}),
        (TOOL_NAME, {"order": "A", "amount": True}),
        (TOOL_NAME, {"order": "A", "amount": "5000"}),
        (TOOL_NAME, {"order": "A", "amount": 0}),
        (TOOL_NAME, {"order": "A\0", "amount": 1}),
    ],
)
def test_mcp_rejects_invalid_and_privileged_arguments(tmp_path, name, arguments):
    dispatcher = RefundDispatcher(
        AgentGuardClient(lambda *args: pytest.fail("submitted")),
        PendingCheckpoint(tmp_path / "pending.json"),
    )
    assert dispatcher.call(name, arguments)["status"] == "invalid_proposal"
    assert not (tmp_path / "pending.json").exists()


def test_mcp_gateway_result_and_host_generated_key(tmp_path):
    calls = []
    path = tmp_path / "pending.json"

    def send(key, payload):
        calls.append((key, payload))
        assert json.loads(path.read_text())["request_id"] == key
        return (
            200,
            b'{"decision":"review","reason":"limit","execution_status":"pending"}',
        )

    dispatcher = RefundDispatcher(
        AgentGuardClient(send), PendingCheckpoint(path), intent=grant()
    )
    result = dispatcher.call(TOOL_NAME, VALID)
    assert (
        result["status"] == "gateway_result"
        and result["result"]["decision"] == "review"
    )
    assert not result["recovery_required"] and not path.exists()
    assert calls == [(result["request_id"], {"tool": "refund", **VALID})]


def test_uncertain_outcome_blocks_new_calls_across_restart_and_recovers_same_key(
    tmp_path,
):
    path = tmp_path / "pending.json"
    calls = []

    def send(key, payload):
        calls.append((key, payload))
        if len(calls) == 1:
            raise TimeoutError()
        return (
            200,
            b'{"decision":"replay","reason":"allow within limit","execution_status":"succeeded"}',
        )

    gateway = AgentGuardClient(send)
    intent = grant()
    dispatcher = RefundDispatcher(gateway, PendingCheckpoint(path), intent=intent)
    first = dispatcher.call(TOOL_NAME, VALID)
    assert first["status"] == "gateway_unconfirmed" and path.exists()
    restarted = RefundDispatcher(gateway, PendingCheckpoint(path), intent=intent)
    assert restarted.call(TOOL_NAME, VALID)["status"] == "recovery_required"
    assert len(calls) == 1
    recovered = restarted.recover()
    assert recovered["result"]["decision"] == "replay"
    assert calls[0] == calls[1] and recovered["request_id"] == first["request_id"]
    assert not path.exists()


def test_provider_uncertainty_retains_checkpoint(tmp_path):
    path = tmp_path / "pending.json"
    dispatcher = RefundDispatcher(
        AgentGuardClient(
            lambda *a: (
                200,
                b'{"decision":"replay","reason":"unknown","execution_status":"uncertain"}',
            )
        ),
        PendingCheckpoint(path),
        intent=grant(),
    )
    assert dispatcher.call(TOOL_NAME, VALID)["recovery_required"]
    assert path.exists()
    assert dispatcher.recover()["recovery_required"]


def test_invalid_checkpoint_blocks_actions(tmp_path):
    path = tmp_path / "pending.json"
    path.write_text("broken")
    dispatcher = RefundDispatcher(
        AgentGuardClient(lambda *args: pytest.fail("submitted")),
        PendingCheckpoint(path),
        intent=grant(),
    )
    assert dispatcher.call(TOOL_NAME, VALID)["status"] == "recovery_required"
    assert dispatcher.recover()["status"] == "recovery_required"
    assert path.read_text() == "broken"


def test_active_submission_lock_blocks_concurrent_operations(tmp_path):
    checkpoint = PendingCheckpoint(tmp_path / "pending.json")
    dispatcher = RefundDispatcher(
        AgentGuardClient(lambda *args: pytest.fail("submitted")),
        checkpoint,
        intent=grant(),
    )
    with checkpoint.exclusive():
        assert dispatcher.call(TOOL_NAME, VALID)["status"] == "recovery_required"
        assert dispatcher.recover()["status"] == "recovery_required"


def test_live_mcp_protocol_roundtrip():
    pytest.importorskip("mcp")
    from app.run_mcp_smoke import run_smoke

    report = asyncio.run(asyncio.wait_for(run_smoke(), timeout=45))
    assert report["passed"], report
