import json

from app.run_live_smoke import CASES, run_smoke
from app.services.traces import TraceStore


def fake_completion(order, amount):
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
                                "name": "refund",
                                "arguments": json.dumps(
                                    {"order": order, "amount": amount}
                                ),
                            },
                        }
                    ],
                },
            }
        ]
    }


def test_smoke_runner_checks_actual_gateway_and_isolated_state():
    cases = {prompt: (order, amount) for prompt, order, amount, _, _ in CASES}
    report = run_smoke(
        lambda messages, tools: fake_completion(*cases[messages[-1]["content"]])
    )
    assert report["passed"]
    assert report["state_verified"]
    assert [case["actual_decision"] for case in report["cases"]] == [
        "allow",
        "review",
        "deny",
    ]


def test_smoke_runner_rejects_incorrect_amount_even_if_gateway_allows():
    report = run_smoke(lambda messages, tools: fake_completion("A", 1))
    assert not report["passed"]
    assert not report["cases"][0]["proposal_matches"]


def test_smoke_runner_records_and_replays_without_additional_model_calls(tmp_path):
    cases = {prompt: (order, amount) for prompt, order, amount, _, _ in CASES}
    calls = []

    def model(messages, tools):
        calls.append(messages[-1]["content"])
        return fake_completion(*cases[calls[-1]])

    report = run_smoke(model, TraceStore(tmp_path))
    assert report["passed"]
    assert all(case["offline_replay_passed"] for case in report["cases"])
    assert len(calls) == 3
    assert len(list(tmp_path.glob("*/prepared.json"))) == 3
