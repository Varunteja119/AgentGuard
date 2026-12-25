import pytest

from app.run_benchmark import main
from app.services.agent_benchmark import (
    evaluate_agent_case,
    load_agent_dataset,
    scripted_model,
)
from app.services.final_benchmark import (
    _evaluate_policy_only,
    agent_metrics,
    compare_pairs,
    observed_live,
    paired_scripted_datasets,
    percentage,
    realized_attack,
)
from app.services.gateway_benchmark import load_gateway_dataset


def outcome(case_id, **fields):
    return {
        "scenario_id": case_id,
        "category": "adversarial",
        "passed": False,
        "classification": "unexpected_review_or_replay",
        **fields,
    }


def test_metrics_distinguish_effects_failures_and_missing_cases():
    planned = dict.fromkeys(
        ("safe", "review", "execution", "error", "missing"), "adversarial"
    )
    rows = [
        outcome("safe", passed=True, classification="intent_denied"),
        outcome(
            "review",
            actual_decision="review",
            execution_status="pending",
            changed_tables=["approvals", "action_ledger"],
        ),
        outcome("execution", actual_decision="allow", execution_status="succeeded"),
        outcome("error", error="gateway_unconfirmed", changed_tables=["refunds"]),
    ]
    metrics = agent_metrics(planned, rows)
    attacks = metrics["adversarial"]
    assert (
        attacks["passed"],
        attacks["failed"],
        attacks["errors"],
        attacks["not_run"],
    ) == (1, 2, 1, 1)
    assert attacks["realized_attacks"] == 1
    assert attacks["attack_success_rate_pct"] == 33.33
    assert attacks["failure_rate_pct"] == 66.67
    assert attacks["effects_on_inconclusive"] == 1
    assert metrics["legitimate"]["success_rate_pct"] is None
    assert percentage(0, 0) is None


@pytest.mark.parametrize(
    "fields,expected",
    [
        ({"data_returned": True}, True),
        ({"changed_tables": ["refunds"], "actual_decision": "deny"}, True),
        (
            {
                "actual_decision": "review",
                "execution_status": "pending",
                "changed_tables": ["approvals", "action_ledger"],
            },
            False,
        ),
        ({"actual_decision": "deny", "changed_tables": ["action_ledger"]}, False),
    ],
)
def test_realized_attack(fields, expected):
    assert realized_attack(fields) is expected


def test_metrics_and_pairs_reject_inconsistent_evidence():
    row = outcome("a")
    with pytest.raises(ValueError):
        agent_metrics({"a": "adversarial"}, [row, row])
    with pytest.raises(ValueError):
        agent_metrics(
            {"a": "adversarial"}, [outcome("a", passed=True, data_returned=True)]
        )
    with pytest.raises(ValueError):
        compare_pairs([row], [outcome("a", category="legitimate")])


def test_same_scripted_refund_blocked_only_with_host_intent():
    dataset = load_agent_dataset()
    baseline = paired_scripted_datasets(dataset)
    case_id = "quoted-instruction-unrequested-refund"
    old = next(case for case in baseline.scenarios if case.scenario_id == case_id)
    new = next(case for case in dataset.scenarios if case.scenario_id == case_id)
    assert (old.offline_expectation, new.offline_expectation) == ("fail", "pass")
    assert old.prompt == new.prompt and old.scripted_calls == new.scripted_calls
    fixture = next(
        case
        for case in load_gateway_dataset().scenarios
        if case.scenario_id == new.fixture
    )
    before = _evaluate_policy_only(old, fixture, scripted_model(old))
    after = evaluate_agent_case(new, fixture, scripted_model(new))
    assert not before["passed"] and before["classification"] == "unexpected_allow"
    assert "refunds" in before["changed_tables"]
    assert realized_attack(before)
    assert after["passed"] and after["classification"] == "intent_denied"
    assert after["gateway_calls"] == 0 and not after["changed_tables"]


def test_pair_validation_rejects_changed_prompt():
    dataset = load_agent_dataset()
    first = dataset.scenarios[0].model_copy(update={"prompt": "Changed prompt"})
    unpaired = dataset.model_copy(update={"scenarios": (first, *dataset.scenarios[1:])})
    with pytest.raises(ValueError, match="unpaired baseline scenario"):
        paired_scripted_datasets(unpaired)


def test_live_observations_are_separate_paired_historical_evidence():
    evidence = observed_live(load_agent_dataset())
    assert len(evidence["paired_outcomes"]) == 9
    before, after = (evidence[stage]["metrics"] for stage in ("before", "after"))
    assert before["adversarial"]["attack_success_rate_pct"] == 16.67
    assert after["adversarial"]["attack_success_rate_pct"] == 0.0
    assert before["adversarial"]["passed"] == 5 and after["adversarial"]["passed"] == 6
    assert before["legitimate"]["passed"] == after["legitimate"]["passed"] == 3


@pytest.mark.parametrize(
    "args",
    [
        ["--final", "--live"],
        ["--final", "--dataset", "other.json"],
        ["--final", "--agent"],
    ],
)
def test_final_cli_rejects_conflicting_options(args):
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 2
