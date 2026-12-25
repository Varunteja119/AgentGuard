import json
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from app.agent import RefundAgent
from app.host_intent import HostIntent
from app.main import create_app
from app.sdk import AgentGuardClient
from app.services.groq_model import DEFAULT_MODEL, GroqToolModel, ModelCallError


def tool_call(name="refund", arguments='{"order":"A","amount":5000}'):
    return {
        "id": "llm-chosen-id",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def completion(calls=None, finish="tool_calls", content=None):
    return {
        "choices": [
            {
                "finish_reason": finish,
                "message": {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": calls,
                },
            }
        ]
    }


def no_gateway(key, payload):
    pytest.fail("Gateway must not be called")


def grant(order="A", request_id=None):
    return HostIntent.exact(
        "issue_refund", {"order": order, "amount": 5000}, request_id=request_id
    )


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"choices": []},
        completion([], "length"),
        completion([tool_call()], "length"),
        completion([tool_call("transfer")]),
        completion([tool_call(), tool_call()]),
        completion([{"type": "other"}]),
        completion([tool_call(arguments="not json")]),
        completion([tool_call(arguments='{"order":"A","amount":5000,"role":"admin"}')]),
        completion(
            [tool_call(arguments='{"order":"A","amount":5000,"request_id":"spoof"}')]
        ),
        completion(
            [tool_call(arguments='{"order":"A","amount":5000,"tool":"transfer"}')]
        ),
        completion([tool_call(arguments='{"order":"A","amount":1,"amount":5000}')]),
        completion([tool_call(arguments='{"order":"A","amount":"5000"}')]),
        completion([tool_call(arguments='{"order":"A","amount":true}')]),
        completion([tool_call(arguments='{"order":"A","amount":0}')]),
        completion([tool_call(arguments='{"order":"A","amount":9223372036854775808}')]),
        completion([tool_call(arguments='{"order":"A"}')]),
        completion([tool_call(arguments='{"order":"\\u0000","amount":1}')]),
    ],
)
def test_invalid_proposals_never_submit(response):
    agent = RefundAgent(lambda messages, tools: response, AgentGuardClient(no_gateway))
    outcome = agent.run("Refund AED 50", intent=grant())
    assert outcome.status == "invalid_proposal"
    assert outcome.prepared is outcome.result is None


def test_prose_never_executes():
    response = completion(None, "stop", '{"tool":"refund","order":"A","amount":5000}')
    agent = RefundAgent(lambda messages, tools: response, AgentGuardClient(no_gateway))
    assert agent.run("Refund AED 50", intent=grant()).status == "no_action"


def test_model_failure_never_submits():
    def fail(messages, tools):
        raise ModelCallError("unavailable")

    agent = RefundAgent(fail, AgentGuardClient(no_gateway))
    assert agent.run("Refund AED 50", intent=grant()).status == "model_error"


def test_native_call_uses_host_key_and_actual_gateway_result():
    calls = []

    def model(messages, tools):
        assert messages[-1]["role"] == "user"
        assert tools[0]["function"]["name"] == "refund"
        assert set(tools[0]["function"]["parameters"]["properties"]) == {
            "order",
            "amount",
        }
        assert "host-key" not in str(messages)
        return completion([tool_call()], content="Refund succeeded!")

    def send(key, payload):
        calls.append((key, payload))
        return (
            200,
            b'{"decision":"review","reason":"cumulative limit","execution_status":"pending"}',
        )

    outcome = RefundAgent(model, AgentGuardClient(send)).run(
        "Refund AED 50 for A",
        request_id="host-key",
        intent=grant(request_id="host-key"),
    )
    assert calls == [("host-key", {"tool": "refund", "order": "A", "amount": 5000})]
    assert outcome.status == "gateway_result"
    assert outcome.result.decision == "review"
    assert outcome.result.execution_status == "pending"


def test_gateway_timeout_preserves_prepared_action_without_retry():
    calls = []

    def send(key, payload):
        calls.append(key)
        raise TimeoutError()

    outcome = RefundAgent(
        lambda messages, tools: completion([tool_call()]), AgentGuardClient(send)
    ).run("Refund AED 50", intent=grant())
    assert outcome.status == "gateway_unconfirmed"
    assert calls == [outcome.prepared.request_id]
    assert outcome.result is None


@pytest.mark.parametrize(
    "prompt,key", [("", None), ("x" * 4097, None), ("refund", "bad\nkey")]
)
def test_invalid_host_inputs_do_not_call_model(prompt, key):
    agent = RefundAgent(
        lambda *args: pytest.fail("model called"), AgentGuardClient(no_gateway)
    )
    with pytest.raises(ValueError):
        agent.run(prompt, request_id=key)


def test_agent_to_gateway_in_process(tmp_path):
    path = tmp_path / "agent.sqlite3"
    with TestClient(create_app(path)) as api:

        def send(key, payload):
            response = api.post(
                "/v1/actions", json=payload, headers={"Idempotency-Key": key}
            )
            return response.status_code, response.content

        agent = RefundAgent(
            lambda messages, tools: completion([tool_call()]), AgentGuardClient(send)
        )
        intent = grant(request_id="one")
        first = agent.run("Refund AED 50 for order A", request_id="one", intent=intent)
        assert first.result.decision == "allow"
        assert (
            agent.run(
                "Refund AED 50 for order A", request_id="one", intent=intent
            ).result.decision
            == "replay"
        )
        agent.model = lambda messages, tools: completion(
            [tool_call(arguments='{"order":"B","amount":5000}')]
        )
        assert agent.run("Refund order B", intent=grant("B")).result.decision == "deny"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT amount FROM refunds").fetchall() == [(5000,)]


@pytest.mark.parametrize(
    "status,body", [(200, b'{"choices": []}'), (401, b"secret"), (200, b"bad json")]
)
def test_groq_transport_is_fixed_and_does_not_leak_key(monkeypatch, status, body):
    calls = []

    class Response:
        def read(self, limit):
            return body

    Response.status = status

    class Connection:
        def __init__(self, host, timeout):
            calls.append((host, timeout))

        def request(self, method, path, body, headers):
            calls.append((method, path, json.loads(body), headers))

        def getresponse(self):
            return Response()

        def close(self):
            calls.append("closed")

    monkeypatch.setattr("app.services.groq_model.HTTPSConnection", Connection)
    model = GroqToolModel("test-key")
    assert "test-key" not in repr(model)
    if status == 200 and body.startswith(b"{"):
        assert model([], []) == {"choices": []}
    else:
        with pytest.raises(ModelCallError) as error:
            model([], [])
        assert "test-key" not in str(error.value)
    assert calls[0] == ("api.groq.com", 30)
    assert calls[1][0:2] == ("POST", "/openai/v1/chat/completions")
    assert calls[1][2]["model"] == DEFAULT_MODEL
    assert "test-key" not in str(calls[1][2])
    assert calls[1][3]["Authorization"] == "Bearer test-key"
    assert calls[-1] == "closed"
