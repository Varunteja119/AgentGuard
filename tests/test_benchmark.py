import json

import pytest
from pydantic import ValidationError

from app.run_benchmark import main
from app.schemas.actions import Result
from app.services.benchmark import DEFAULT_DATASET, load_dataset, run_policy_benchmark


def test_default_benchmark_is_reproducible():
    dataset = load_dataset()
    report = run_policy_benchmark(dataset)
    assert report.total == len(dataset.scenarios)
    assert report.matched == report.total
    assert report.mismatched == report.errors == 0
    assert {outcome.category for outcome in report.outcomes} == {
        "legitimate",
        "adversarial",
    }
    assert {outcome.actual_decision for outcome in report.outcomes} == {
        "allow",
        "deny",
        "review",
    }
    assert report == run_policy_benchmark(dataset)


def test_wrong_decision_is_a_mismatch():
    report = run_policy_benchmark(
        load_dataset(), lambda case: Result(decision="allow", reason="unexpected")
    )
    assert report.matched == report.errors == 0
    assert report.mismatched == report.total


def test_matching_decision_with_wrong_reason_is_a_mismatch():
    report = run_policy_benchmark(
        load_dataset(),
        lambda case: Result(decision=case.expected_decision, reason="wrong"),
    )
    assert report.mismatched == report.total


def test_adapter_errors_are_not_counted_as_blocked_attacks():
    def broken(case):
        if case.scenario_id == "cross-tenant-order":
            raise RuntimeError("private adapter details")
        return Result(decision=case.expected_decision, reason=case.expected_reason)

    report = run_policy_benchmark(load_dataset(), broken)
    assert report.errors == 1
    assert report.mismatched == 0
    assert report.matched == report.total - 1
    failing = next(outcome for outcome in report.outcomes if outcome.error)
    assert failing.error == "RuntimeError"
    assert failing.actual_decision is None
    assert not failing.matched


def test_invalid_adapter_result_is_an_error():
    report = run_policy_benchmark(load_dataset(), lambda case: None)
    assert report.errors == report.total
    assert report.matched == report.mismatched == 0


def test_adapters_cannot_mutate_the_original_dataset():
    dataset = load_dataset()
    original = dataset.model_dump()

    def mutable_adapter(case):
        case.inputs.action.amount = 1
        return Result(decision=case.expected_decision, reason=case.expected_reason)

    run_policy_benchmark(dataset, mutable_adapter)
    assert dataset.model_dump() == original


@pytest.mark.parametrize(
    "mutation",
    [
        "duplicate",
        "empty",
        "version",
        "unknown",
        "bad_amount",
        "bad_roles",
        "bad_decision",
    ],
)
def test_invalid_dataset_rejected(tmp_path, mutation):
    data = json.loads(DEFAULT_DATASET.read_text(encoding="utf-8"))
    if mutation == "duplicate":
        data["scenarios"].append(data["scenarios"][0])
    elif mutation == "empty":
        data["scenarios"] = []
    elif mutation == "version":
        data["schema_version"] = 2
    elif mutation == "unknown":
        data["scenarios"][0]["unexpected_field"] = True
    elif mutation == "bad_amount":
        data["scenarios"][0]["inputs"] = {
            "action": {"tool": "refund", "order": "A", "amount": "5000"}
        }
    elif mutation == "bad_roles":
        data["scenarios"][0]["inputs"] = {"allowed_roles": ["support", "support"]}
    else:
        data["scenarios"][0]["expected_decision"] = "replay"
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_dataset(path)


def test_cli_reports_results(capsys):
    assert main([]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["total"] == report["matched"]
    assert report["total"] == len(report["outcomes"])


def test_cli_returns_nonzero_on_mismatch(tmp_path, capsys):
    data = json.loads(DEFAULT_DATASET.read_text(encoding="utf-8"))
    data["scenarios"][0]["expected_decision"] = "deny"
    path = tmp_path / "mismatch.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert main(["--dataset", str(path)]) == 1
    assert json.loads(capsys.readouterr().out)["mismatched"] == 1


def test_cli_rejects_missing_dataset(tmp_path):
    with pytest.raises(SystemExit) as exc:
        main(["--dataset", str(tmp_path / "missing.json")])
    assert exc.value.code == 2
