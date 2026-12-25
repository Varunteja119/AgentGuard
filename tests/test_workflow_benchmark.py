import json

import pytest
from pydantic import ValidationError

from app.run_benchmark import main
from app.services import workflow_benchmark as benchmark

DATASET = benchmark.load_workflow_dataset()


@pytest.mark.parametrize("case", DATASET.scenarios, ids=lambda c: c.scenario_id)
def test_workflow_case(case):
    result = benchmark.evaluate_workflow(case)
    assert result["passed"], result
    assert result["completed_steps"] == len(case.steps)


def test_hidden_duplicate_provider_call_is_detected(monkeypatch):
    real_execute = benchmark.execute_next

    def compromised(sessions, provider):
        result = real_execute(sessions, provider)
        if result and result.status == "succeeded":
            # Provider idempotency would hide this extra invocation in receipt totals.
            provider.refund(provider.calls[-1])
        return result

    monkeypatch.setattr(benchmark, "execute_next", compromised)
    case = next(c for c in DATASET.scenarios if c.scenario_id == "queued-exactly-once")
    result = benchmark.evaluate_workflow(case)
    assert not result["passed"]
    assert result["steps"][-1]["actual"] == "succeeded"
    assert result["steps"][-1]["failed_tables"] == ["provider_calls"]


def test_unexpected_error_is_not_reported_as_blocked_attack():
    def broken(case):
        raise RuntimeError("private details")

    report = benchmark.run_workflow_benchmark(DATASET, broken)
    assert report["errors"] == report["total"]
    assert report["matched"] == report["mismatched"] == 0
    assert report["outcomes"][0]["error"] == "RuntimeError"


@pytest.mark.parametrize(
    "mutation", ["duplicate", "missing_amount", "invalid_option", "unknown_state"]
)
def test_workflow_schema_rejects_invalid_fixtures(mutation, tmp_path):
    data = DATASET.model_dump(mode="json")
    if mutation == "duplicate":
        data["scenarios"].append(data["scenarios"][0])
    elif mutation == "missing_amount":
        data["scenarios"][0]["steps"][0]["amount"] = None
    elif mutation == "invalid_option":
        data["scenarios"][0]["steps"][0]["retry"] = True
    else:
        data["scenarios"][0]["steps"][0]["changes"]["unknown"] = {}
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValidationError):
        benchmark.load_workflow_dataset(path)


def test_workflow_cli_fails_on_state_mismatch(tmp_path, capsys):
    case = DATASET.scenarios[0].model_dump(mode="json")
    case["steps"][0]["changes"]["jobs"]["target"] = "succeeded:1:8000"
    path = tmp_path / "mismatch.json"
    path.write_text(
        json.dumps({"schema_version": 1, "scenarios": [case]}), encoding="utf-8"
    )
    assert main(["--workflow", "--dataset", str(path)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["mismatched"] == 1
    assert report["outcomes"][0]["steps"][0]["failed_tables"] == ["jobs"]
