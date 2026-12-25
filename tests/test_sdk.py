import json
import sqlite3
from contextlib import closing
from http.client import HTTPException

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import create_app
from app.schemas.actions import Action
from app.sdk import (
    MAX_RESPONSE_BYTES,
    AgentGuardClient,
    GatewayCallError,
    LoopbackTransport,
)

PROPOSAL = {"tool": "refund", "order": "A", "amount": 5000}
ALLOW = b'{"decision":"allow","reason":"within limit","execution_status":"pending"}'


def test_prepare_snapshots_proposal_and_keys_are_unique():
    proposal = dict(PROPOSAL)
    first = AgentGuardClient.prepare_action(proposal)
    second = AgentGuardClient.prepare_action(proposal)
    assert first.request_id != second.request_id
    proposal["amount"] = 1
    assert first.amount == 5000
    with pytest.raises(ValidationError):
        first.amount = 1


@pytest.mark.parametrize(
    "field", ["role", "tenant_id", "actor_id", "request_id", "policy"]
)
def test_agent_cannot_supply_trusted_context(field):
    with pytest.raises(ValidationError):
        AgentGuardClient.prepare_action({**PROPOSAL, field: "injected"})


def test_mutated_input_and_invalid_key_are_rejected():
    action = Action.model_validate(PROPOSAL)
    action.amount = 0
    with pytest.raises(ValidationError):
        AgentGuardClient.prepare_action(action)
    with pytest.raises(ValidationError):
        AgentGuardClient.prepare_action(PROPOSAL, request_id="bad\nkey")


def test_submit_rejects_unprepared_agent_payload():
    client = AgentGuardClient(lambda key, payload: pytest.fail("transport called"))
    with pytest.raises(TypeError):
        client.submit(Action.model_validate(PROPOSAL))


def test_sdk_sends_only_action_and_stable_header_key():
    calls = []

    def send(key, payload):
        calls.append((key, payload))
        return 200, ALLOW

    client = AgentGuardClient(send)
    prepared = client.prepare_action(PROPOSAL, request_id="host-1")
    first = client.submit(prepared)
    client.submit(prepared)
    assert calls == [("host-1", PROPOSAL), ("host-1", PROPOSAL)]
    assert first.decision == "allow"
    assert first.execution_status == "pending"


@pytest.mark.parametrize("error", [TimeoutError, ConnectionError, HTTPException])
def test_transport_failure_has_no_automatic_retry(error):
    calls = []

    def send(key, payload):
        calls.append(key)
        if len(calls) == 1:
            raise error("unknown outcome")
        return 200, ALLOW

    client = AgentGuardClient(send)
    prepared = client.prepare_action(PROPOSAL)
    with pytest.raises(GatewayCallError) as exc:
        client.submit(prepared)
    assert exc.value.request_id == prepared.request_id
    assert calls == [prepared.request_id]
    assert client.submit(prepared).execution_status == "pending"
    assert calls == [prepared.request_id, prepared.request_id]


@pytest.mark.parametrize(
    "response",
    [
        (503, b"unavailable"),
        (302, b"redirect"),
        (422, b"invalid"),
        (200, b"invalid json"),
        (200, b'{"decision":"allow"}'),
        (200, b'{"decision":"invented","reason":"bad"}'),
        (200, b'{"decision":"allow","reason":"x","unexpected":true}'),
        (200, b"x" * (MAX_RESPONSE_BYTES + 1)),
        (200, "not bytes"),
        None,
    ],
)
def test_invalid_responses_never_confirm_execution(response):
    client = AgentGuardClient(lambda key, payload: response)
    prepared = client.prepare_action(PROPOSAL)
    with pytest.raises(GatewayCallError) as error:
        client.submit(prepared)
    assert error.value.request_id == prepared.request_id


@pytest.mark.parametrize(
    "settings",
    [
        {"host": "example.com"},
        {"host": "192.168.1.1"},
        {"host": "0.0.0.0"},
        {"port": 0},
        {"port": 65536},
        {"timeout": 0},
        {"timeout": float("inf")},
    ],
)
def test_default_transport_requires_local_safe_settings(settings):
    with pytest.raises(ValueError):
        LoopbackTransport(**settings)


def test_http_transport_sends_direct_post_and_closes(monkeypatch):
    calls = []

    class FakeResponse:
        status = 302

        def read(self, limit):
            calls.append(("read", limit))
            return b"redirect"

    class FakeConnection:
        def __init__(self, host, port, *, timeout):
            calls.append((host, port, timeout))

        def request(self, method, path, *, body, headers):
            calls.append((method, path, json.loads(body), headers))

        def getresponse(self):
            return FakeResponse()

        def close(self):
            calls.append("closed")

    monkeypatch.setattr("app.sdk.HTTPConnection", FakeConnection)
    client = AgentGuardClient(LoopbackTransport())
    with pytest.raises(GatewayCallError) as error:
        client.submit(client.prepare_action(PROPOSAL, request_id="trusted-1"))
    assert error.value.status == 302
    assert calls == [
        ("127.0.0.1", 8000, 10.0),
        (
            "POST",
            "/v1/actions",
            PROPOSAL,
            {"Content-Type": "application/json", "Idempotency-Key": "trusted-1"},
        ),
        ("read", MAX_RESPONSE_BYTES + 1),
        "closed",
    ]


def test_sdk_through_real_local_api_in_process(tmp_path):
    path = tmp_path / "sdk.sqlite3"
    with TestClient(create_app(path)) as api:

        def send(key, payload):
            response = api.post(
                "/v1/actions", json=payload, headers={"Idempotency-Key": key}
            )
            return response.status_code, response.content

        client = AgentGuardClient(send)
        prepared = client.prepare_action(PROPOSAL)
        assert client.submit(prepared).decision == "allow"
        assert client.submit(prepared).decision == "replay"
        assert (
            client.submit(client.prepare_action({**PROPOSAL, "order": "B"})).decision
            == "deny"
        )
        assert (
            client.submit(client.prepare_action({**PROPOSAL, "amount": 10001})).decision
            == "review"
        )
        conflict = client.prepare_action(
            {**PROPOSAL, "amount": 1}, request_id=prepared.request_id
        )
        assert client.submit(conflict).decision == "deny"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT amount FROM refunds").fetchall() == [(5000,)]
