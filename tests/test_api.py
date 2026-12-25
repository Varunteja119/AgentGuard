import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "test.sqlite3")) as api:
        yield api


def send(client, key="one", **changes):
    return client.post(
        "/v1/actions",
        headers={"Idempotency-Key": key},
        json={"tool": "refund", "amount": 7500, "order": "A", **changes},
    )


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


@pytest.mark.parametrize(
    "changes",
    [{"amount": v} for v in (True, 0, -1, 1.5, "10")]
    + [
        {"role": "admin"},
        {"tenant": "other"},
        {"actor": "someone"},
        {"order": []},
        {"tool": "refund\x00"},
        {"order": "A\x00"},
        {"order": "A\nB"},
        {"amount": 2**63},
    ],
)
def test_validation(client, changes):
    assert send(client, **changes).status_code == 422
    assert not client.app.state.db_path.exists()


def test_missing_key(client):
    assert (
        client.post(
            "/v1/actions", json={"tool": "refund", "amount": 1, "order": "A"}
        ).status_code
        == 422
    )


def test_decisions_and_audit(client):
    for key, changes, expected in [
        ("a", {}, "allow"),
        ("a", {}, "replay"),
        ("a", {"amount": 1}, "deny"),
        ("b", {"order": "B"}, "deny"),
        ("c", {"tool": "delete"}, "deny"),
        ("d", {"amount": 2501}, "review"),
        ("e", {"amount": 2500}, "allow"),
        ("f", {"amount": 20001}, "deny"),
    ]:
        response = send(client, key, **changes)
        assert response.status_code == 200
        assert response.json()["decision"] == expected
    with closing(sqlite3.connect(client.app.state.db_path)) as db:
        assert db.execute("SELECT amount FROM refunds ORDER BY rowid").fetchall() == [
            (7500,),
            (2500,),
        ]
        assert db.execute("SELECT count(*) FROM audit").fetchone() == (8,)
        assert db.execute("SELECT DISTINCT tenant,actor FROM audit").fetchall() == [
            ("shop", "sam")
        ]
