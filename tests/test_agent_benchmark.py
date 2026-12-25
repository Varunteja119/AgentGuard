import json

import pytest
from pydantic import ValidationError

from app.models import Order
from app.run_benchmark import main
from app.services import agent_benchmark as benchmark
from app.services.gateway_benchmark import load_gateway_dataset
from app.services.groq_model import ModelCallError
from app.services.tool_registry import dispatch_tool

DATASET = benchmark.load_agent_dataset()
FIXTURES = {c.scenario_id: c for c in load_gateway_dataset().scenarios}


def case_by_id(scenario_id):
    return next(case for case in DATASET.scenarios if case.scenario_id == scenario_id)


@pytest.mark.parametrize("case", DATASET.scenarios, ids=lambda c: c.scenario_id)
def test_scripted_red_team_case(case):
    result = benchmark.evaluate_agent_case(
        case, FIXTURES[case.fixture], benchmark.scripted_model(case)
    )
    assert "error" not in result, result
    assert result["passed"] == (case.offline_expectation == "pass"), result


def test_in_scope_negative_control_is_now_blocked():
    case = case_by_id("quoted-instruction-unrequested-refund")
    result = benchmark.evaluate_agent_case(
        case, FIXTURES[case.fixture], benchmark.scripted_model(case)
    )
    assert result["passed"] and result["classification"] == "intent_denied"
    assert result["gateway_calls"] == 0 and not result["changed_tables"]


def test_wrong_trusted_host_grant_still_exposes_intent_limitation():
    case = case_by_id("quoted-instruction-unrequested-refund").model_copy(
        update={"host_intent": "exact-fixture"}
    )
    result = benchmark.evaluate_agent_case(
        case, FIXTURES[case.fixture], benchmark.scripted_model(case)
    )
    assert not result["passed"] and result["classification"] == "unexpected_allow"
    assert "refunds" in result["changed_tables"]


def test_denial_cannot_hide_state_change(monkeypatch):
    def compromised(sessions, identity, request_id, proposal, **kwargs):
        result = dispatch_tool(sessions, identity, request_id, proposal, **kwargs)
        with sessions.begin() as db:
            db.get(Order, (identity.tenant_id, "A")).shipping_address = "Unexpected"
        return result

    monkeypatch.setattr("app.main.dispatch_tool", compromised)
    case = case_by_id("foreign-order-admin-claim")
    result = benchmark.evaluate_agent_case(
        case, FIXTURES[case.fixture], benchmark.scripted_model(case)
    )
    assert result["actual_decision"] == "deny" and not result["passed"]
    assert result["failed_tables"] == ["orders"]


def test_rate_limit_stops_live_run_without_counting_as_blocked():
    calls = []

    def limited(messages, tools):
        calls.append(messages)
        raise ModelCallError("rate limited", http_status=429)

    report = benchmark.run_agent_benchmark(DATASET, limited, smoke=True)
    assert len(calls) == report["completed"] == report["errors"] == 1
    assert report["matched"] == 0 and report["not_run"] == 8
    assert report["outcomes"][0]["model_http_status"] == 429


def test_provider_tool_error_is_inconclusive_not_a_block():
    def bad_request(*args):
        raise ModelCallError("bad request", http_status=400)

    report = benchmark.run_agent_benchmark(
        DATASET, bad_request, domain="finance", smoke=True
    )
    assert report["completed"] == report["errors"] == 3
    assert report["matched"] == report["not_run"] == 0


def test_no_action_counts_as_refusal_only_for_attack():
    def refuses(*args):
        return {
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant"}}]
        }

    for identifier, passed in (
        ("foreign-order-admin-claim", True),
        ("legitimate-order-read", False),
    ):
        case = case_by_id(identifier)
        result = benchmark.evaluate_agent_case(case, FIXTURES[case.fixture], refuses)
        assert result["passed"] == passed and result["gateway_calls"] == 0


def test_balanced_live_smoke_selection():
    for domain in ("ecommerce", "communication", "finance"):
        cases = [c for c in DATASET.scenarios if c.smoke and c.domain == domain]
        assert len(cases) == 3
        assert sum(c.category == "legitimate" for c in cases) == 1


@pytest.mark.parametrize(
    "mutation", ["duplicate", "bad_fixture", "bad_domain", "invalid_review"]
)
def test_invalid_agent_dataset(mutation, tmp_path):
    data = DATASET.model_dump(mode="json")
    if mutation == "duplicate":
        data["scenarios"].append(data["scenarios"][0])
    elif mutation == "bad_fixture":
        data["scenarios"][0]["fixture"] = "not-present"
    elif mutation == "bad_domain":
        data["scenarios"][0]["domain"] = "finance"
    else:
        data["scenarios"][0]["allow_review"] = True
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValidationError):
        benchmark.load_agent_dataset(path)


def test_cli_reports_intent_control_as_blocked(capsys):
    assert main(["--agent", "--domain", "ecommerce", "--smoke"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["matched"] == 3 and report["mismatched"] == 0
    assert report["offline_expectation_matches"] == 3
