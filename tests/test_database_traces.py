import os
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from test_gateway import setup_shop

from app.database import create_db_engine
from app.main import create_app
from app.models import ActionLedger, AgentTrace, Base, Refund
from app.schemas.actions import Action
from app.services.database_traces import (
    TraceStorageError,
    export_trace,
    recorded_submit,
)
from app.services.postgres import Identity
from app.services.traces import TraceStore, replay_trace

ACTION = Action(tool="refund", order="A", amount=5000)


@pytest.fixture
def sessions():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        Base.metadata.create_all(conn)
    try:
        yield sessionmaker(engine)
    finally:
        engine.dispose()


def exercise(factory, tmp_path):
    first, second, _, _ = setup_shop(factory)
    other = setup_shop(factory)[0]
    allowed = recorded_submit(factory, first, "one", ACTION)
    replayed = recorded_submit(factory, first, "one", ACTION)
    actor_conflict = recorded_submit(factory, second, "one", ACTION)
    payload_conflict = recorded_submit(
        factory, first, "one", Action(tool="refund", order="A", amount=1)
    )
    foreign = recorded_submit(factory, other, "one", ACTION)
    assert allowed.decision == foreign.decision == "allow"
    assert replayed.decision == "replay"
    assert actor_conflict.decision == payload_conflict.decision == "deny"
    assert all(
        result.trace_recording_status == "recorded"
        for result in [allowed, replayed, actor_conflict, payload_conflict, foreign]
    )
    assert (
        len(
            {
                result.trace_id
                for result in [
                    allowed,
                    replayed,
                    actor_conflict,
                    payload_conflict,
                    foreign,
                ]
            }
        )
        == 5
    )
    with factory.begin() as db:
        for result in [allowed, replayed, actor_conflict, payload_conflict]:
            row = db.get(AgentTrace, (first.tenant_id, result.trace_id))
            assert row.status == "gateway_result"
            assert row.result["decision"] == result.decision
            assert row.ledger_request_id == (
                "one" if result in (allowed, replayed) else None
            )
        assert db.get(AgentTrace, (first.tenant_id, foreign.trace_id)) is None
        assert (
            len(
                db.scalars(
                    select(Refund).where(Refund.tenant_id == first.tenant_id)
                ).all()
            )
            == 1
        )
    for wrong in [second, other]:
        with pytest.raises(TraceStorageError, match="unavailable"):
            export_trace(factory, wrong, allowed.trace_id, TraceStore(tmp_path))
    handle = export_trace(factory, first, allowed.trace_id, TraceStore(tmp_path))
    report = replay_trace(handle.path)
    assert report["matched"] and report["historical_result_confirmed"]
    assert report["recorded_decision"] == "allow"


def test_tenant_scoped_database_traces_and_export(sessions, tmp_path):
    exercise(sessions, tmp_path)


def test_api_records_before_gateway_transaction(sessions, monkeypatch):
    identity = setup_shop(sessions)[0]
    from app.services.postgres import submit_action as real_submit

    def checked_submit(factory, caller, request_id, action, **kwargs):
        with factory.begin() as db:
            row = db.scalar(
                select(AgentTrace).where(AgentTrace.tenant_id == caller.tenant_id)
            )
            assert row.status == "prepared" and row.result is None
            assert db.get(ActionLedger, (caller.tenant_id, request_id)) is None
        return real_submit(factory, caller, request_id, action, **kwargs)

    monkeypatch.setattr("app.services.database_traces.submit_action", checked_submit)
    with TestClient(
        create_app(sessions=sessions, auth_required=False, identity=identity)
    ) as api:
        response = api.post(
            "/v1/actions", json=ACTION.model_dump(), headers={"Idempotency-Key": "one"}
        )
    assert response.status_code == 200
    body = response.json()
    assert body["trace_recording_status"] == "recorded"
    with sessions.begin() as db:
        assert (
            db.get(
                AgentTrace, (identity.tenant_id, UUID(body["trace_id"]))
            ).ledger_request_id
            == "one"
        )


def test_trace_preparation_failure_blocks_gateway(sessions, monkeypatch):
    identity = setup_shop(sessions)[0]

    def fail(*args, **kwargs):
        raise SQLAlchemyError("trace storage down")

    monkeypatch.setattr("app.services.database_traces.begin_trace", fail)
    monkeypatch.setattr(
        "app.services.database_traces.submit_action",
        lambda *a, **k: pytest.fail("submitted"),
    )
    with TestClient(
        create_app(sessions=sessions, auth_required=False, identity=identity)
    ) as api:
        response = api.post(
            "/v1/actions", json=ACTION.model_dump(), headers={"Idempotency-Key": "one"}
        )
    assert response.status_code == 503
    assert "Action not submitted" in response.json()["detail"]


def test_trace_finalization_failure_preserves_gateway_result(
    sessions, tmp_path, monkeypatch
):
    identity = setup_shop(sessions)[0]

    def fail(*args, **kwargs):
        raise SQLAlchemyError("trace storage down")

    monkeypatch.setattr("app.services.database_traces.finish_trace", fail)
    result = recorded_submit(sessions, identity, "one", ACTION)
    assert result.execution_status == "succeeded"
    assert result.trace_recording_status == "incomplete"
    with sessions.begin() as db:
        row = db.get(AgentTrace, (identity.tenant_id, result.trace_id))
        assert row.status == "prepared" and row.result is None
        assert (
            db.get(ActionLedger, (identity.tenant_id, "one")).execution_status
            == "succeeded"
        )
    handle = export_trace(sessions, identity, result.trace_id, TraceStore(tmp_path))
    assert not replay_trace(handle.path)["historical_result_confirmed"]


def test_gateway_failure_records_unconfirmed(sessions, monkeypatch):
    identity = setup_shop(sessions)[0]

    def fail(*args, **kwargs):
        raise SQLAlchemyError("unknown")

    monkeypatch.setattr("app.services.database_traces.submit_action", fail)
    with pytest.raises(SQLAlchemyError):
        recorded_submit(sessions, identity, "one", ACTION)
    with sessions.begin() as db:
        trace = db.scalar(select(AgentTrace))
        assert trace.status == "gateway_unconfirmed" and trace.result is None
        assert trace.ledger_request_id is None


def test_missing_identity_does_not_create_invalid_trace(sessions):
    identity = Identity(uuid4(), uuid4())
    result = recorded_submit(sessions, identity, "one", ACTION)
    assert result.decision == "deny" and result.trace_id is None
    with sessions.begin() as db:
        assert db.scalar(select(AgentTrace)) is None


@pytest.mark.skipif(
    os.environ.get("AGENTGUARD_TEST_POSTGRES") != "1",
    reason="requires migrated local PostgreSQL",
)
def test_live_database_traces(tmp_path):
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            outer = conn.begin()
            try:
                exercise(
                    sessionmaker(conn, join_transaction_mode="create_savepoint"),
                    tmp_path,
                )
            finally:
                outer.rollback()
    finally:
        engine.dispose()
