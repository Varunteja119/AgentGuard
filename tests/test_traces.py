import json

import pytest

from app.replay_agent import main
from app.sdk import AgentGuardClient, GatewayCallError
from app.services.traces import (
    RecordingClient,
    TraceError,
    TraceStore,
    load_trace,
    replay_trace,
)

PROPOSAL = {"tool": "refund", "order": "A", "amount": 5000}


@pytest.mark.parametrize(
    "decision,execution",
    [
        ("allow", "succeeded"),
        ("review", "pending"),
        ("deny", "not_executed"),
        ("replay", "uncertain"),
    ],
)
def test_record_before_submission_and_offline_replay(tmp_path, decision, execution):
    calls = []

    def transport(key, payload):
        calls.append((key, payload))
        paths = list(tmp_path.glob("*/prepared.json"))
        assert len(paths) == 1
        assert json.loads(paths[0].read_text())["prepared"]["request_id"] == key
        assert not (paths[0].parent / "outcome.json").exists()
        return 200, json.dumps(
            {"decision": decision, "reason": "test", "execution_status": execution}
        ).encode()

    gateway = RecordingClient(AgentGuardClient(transport), TraceStore(tmp_path))
    prepared = gateway.prepare_action(PROPOSAL, request_id="host-key")
    result = gateway.submit(prepared)
    path = gateway.last_trace.path
    preparation, completion = load_trace(path)
    assert preparation.prepared == prepared
    assert completion.result.model_dump() == result.model_dump()
    assert not gateway.recording_error
    before = {
        name: (path / name).read_bytes() for name in ("prepared.json", "outcome.json")
    }
    report = replay_trace(path)
    assert report["matched"] and report["historical_result_confirmed"]
    assert report["recorded_decision"] == decision
    assert calls == [("host-key", PROPOSAL)]
    assert before == {name: (path / name).read_bytes() for name in before}


def test_uncertain_gateway_result_remains_uncertain(tmp_path):
    calls = []

    def timeout(key, payload):
        calls.append(key)
        raise TimeoutError()

    gateway = RecordingClient(AgentGuardClient(timeout), TraceStore(tmp_path))
    prepared = gateway.prepare_action(PROPOSAL)
    with pytest.raises(GatewayCallError):
        gateway.submit(prepared)
    report = replay_trace(gateway.last_trace.path)
    assert report["recorded_status"] == "gateway_unconfirmed"
    assert report["replayed_status"] == "gateway_unconfirmed"
    assert report["matched"] and not report["historical_result_confirmed"]
    assert calls == [prepared.request_id]


def test_interrupted_trace_is_not_claimed_successful(tmp_path):
    prepared = AgentGuardClient.prepare_action(PROPOSAL)
    handle = TraceStore(tmp_path).begin(prepared)
    report = replay_trace(handle.path)
    assert report["recorded_status"] == "incomplete"
    assert report["replayed_status"] == "gateway_unconfirmed"
    assert not report["historical_result_confirmed"]


def test_preparation_write_failure_blocks_transport(tmp_path):
    root = tmp_path / "file-not-directory"
    root.write_text("existing")
    gateway = RecordingClient(
        AgentGuardClient(lambda *args: pytest.fail("submitted")), TraceStore(root)
    )
    with pytest.raises(TraceError):
        gateway.submit(gateway.prepare_action(PROPOSAL))


def test_recording_failure_after_submission_preserves_result(tmp_path, monkeypatch):
    store = TraceStore(tmp_path)

    def broken(handle, result):
        raise TraceError("write failed")

    monkeypatch.setattr(store, "finish", broken)
    gateway = RecordingClient(
        AgentGuardClient(
            lambda *args: (
                200,
                b'{"decision":"allow","reason":"ok","execution_status":"succeeded"}',
            )
        ),
        store,
    )
    result = gateway.submit(gateway.prepare_action(PROPOSAL))
    assert result.execution_status == "succeeded"
    assert gateway.recording_error
    assert replay_trace(gateway.last_trace.path)["recorded_status"] == "incomplete"


def captured_trace(tmp_path):
    gateway = RecordingClient(
        AgentGuardClient(lambda *args: (200, b'{"decision":"deny","reason":"test"}')),
        TraceStore(tmp_path),
    )
    gateway.submit(gateway.prepare_action(PROPOSAL))
    return gateway.last_trace.path


@pytest.mark.parametrize(
    "mutation", ["prepared", "foreign-id", "invalid-status", "malformed"]
)
def test_corrupt_or_inconsistent_trace_is_rejected(tmp_path, mutation):
    path = captured_trace(tmp_path)
    if mutation == "prepared":
        file = path / "prepared.json"
        value = json.loads(file.read_text())
        value["prepared"]["amount"] = 9000
    elif mutation == "foreign-id":
        file = path / "outcome.json"
        value = json.loads(file.read_text())
        value["trace_id"] = "00000000-0000-0000-0000-000000000001"
    elif mutation == "invalid-status":
        file = path / "outcome.json"
        value = json.loads(file.read_text())
        value["status"] = "gateway_unconfirmed"
    else:
        (path / "outcome.json").write_text("{")
        with pytest.raises(TraceError):
            replay_trace(path)
        return
    file.write_text(json.dumps(value))
    with pytest.raises(TraceError):
        replay_trace(path)


def test_outcome_record_not_overwritten(tmp_path):
    store = TraceStore(tmp_path)
    handle = store.begin(AgentGuardClient.prepare_action(PROPOSAL))
    store.finish(handle, None)
    with pytest.raises(TraceError):
        store.finish(handle, None)


def test_replay_cli(tmp_path, capsys):
    path = captured_trace(tmp_path)
    assert main([str(path)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["matched"] and report["mode"] == "offline_recorded_response"
