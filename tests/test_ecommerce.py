import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from test_gateway import policy_config, setup_shop

from app.database import create_db_engine
from app.main import create_app
from app.models import (
    ActionLedger,
    Actor,
    AuditLog,
    Base,
    ExecutionJob,
    Order,
    Refund,
    ToolReceipt,
)
from app.schemas.policies import PolicyConfig
from app.schemas.tools import ToolProposal
from app.services.approvals import (
    ApprovalError,
    approve_approval,
    cancel_approval,
    list_pending_approvals,
    reject_approval,
)
from app.services.policies import publish_policy
from app.services.tool_registry import dispatch_tool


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


def config(version=2, *, review=True, roles=None):
    roles = roles or ["support"]
    return PolicyConfig.model_validate(
        policy_config(version).model_dump()
        | {
            "tools": {
                "get_order": {"allowed_roles": roles, "require_approval": False},
                "cancel_order": {"allowed_roles": roles, "require_approval": review},
                "update_address": {"allowed_roles": roles, "require_approval": review},
            }
        }
    )


def setup(factory, *, review=True):
    support, reviewer, guest, admin = setup_shop(factory)
    with factory.begin() as db:
        db.get(Actor, (support.tenant_id, reviewer.actor_id)).role = "approver"
        db.get(Order, (support.tenant_id, "A")).status = "processing"
        publish_policy(db, admin, config(review=review))
    return support, reviewer, guest, admin


def call(factory, actor, key, tool, /, **arguments):
    return dispatch_tool(
        factory, actor, key, ToolProposal(tool=tool, arguments=arguments), queued=True
    )


def review(factory, reviewer, result):
    pending = next(
        item
        for item in list_pending_approvals(factory, reviewer)
        if item.approval_id == result.approval_id
    )
    return approve_approval(
        factory,
        reviewer,
        result.approval_id,
        expected_payload_hash=pending.payload_hash,
        queued=True,
    )


def exercise(factory):
    support, reviewer, guest, _ = setup(factory)
    other, other_reviewer, _, _ = setup(factory)
    with factory.begin() as db:
        db.add(
            Order(
                tenant_id=other.tenant_id,
                order_id="B",
                paid_amount=100,
                currency="AED",
                status="processing",
            )
        )
    read = call(factory, support, "read", "get_order", order="A")
    assert read.decision == "allow" and read.data == {
        "order": "A",
        "status": "processing",
        "version": 1,
        "paid_amount": 30000,
        "currency": "AED",
    }
    assert call(factory, guest, "guest", "get_order", order="A").decision == "deny"
    assert (
        call(factory, support, "foreign", "get_order", order="B").reason
        == "order unavailable"
    )
    change = call(
        factory,
        support,
        "address",
        "update_address",
        order="A",
        expected_version=1,
        address="New Synthetic Address",
    )
    assert change.decision == "review"
    cancel = call(
        factory, support, "cancel", "cancel_order", order="A", expected_version=1
    )
    assert cancel.decision == "review"
    with factory.begin() as db:
        assert db.get(Order, (support.tenant_id, "A")).shipping_address is None
        assert db.get(ToolReceipt, (support.tenant_id, "address")) is None
    with pytest.raises(ApprovalError):
        approve_approval(
            factory, other_reviewer, change.approval_id, expected_payload_hash="wrong"
        )
    with pytest.raises(ApprovalError):
        approve_approval(
            factory, support, change.approval_id, expected_payload_hash="wrong"
        )
    with pytest.raises(ApprovalError, match="payload changed"):
        approve_approval(
            factory, reviewer, change.approval_id, expected_payload_hash="wrong"
        )
    assert review(factory, reviewer, change).execution_status == "succeeded"
    assert call(factory, support, "read", "get_order", order="A").data == read.data
    assert (
        call(
            factory,
            support,
            "address",
            "update_address",
            order="A",
            expected_version=1,
            address="New Synthetic Address",
        ).data["version"]
        == 2
    )
    assert (
        call(
            factory,
            support,
            "address",
            "update_address",
            order="A",
            expected_version=1,
            address="Different",
        ).reason
        == "request ID conflict"
    )
    blocked = review(factory, reviewer, cancel)
    assert blocked.status == "pending" and blocked.reason == "stale order version"
    new_cancel = call(
        factory, support, "cancel2", "cancel_order", order="A", expected_version=2
    )
    assert review(factory, reviewer, new_cancel).execution_status == "succeeded"
    assert (
        call(
            factory,
            support,
            "edit_cancelled",
            "update_address",
            order="A",
            expected_version=3,
            address="Other",
        ).reason
        == "order not editable"
    )
    with factory.begin() as db:
        order = db.get(Order, (support.tenant_id, "A"))
        assert (
            order.status,
            order.version,
            order.shipping_address,
            order.paid_amount,
        ) == ("cancelled", 3, "New Synthetic Address", 30000)
        assert db.get(Order, (other.tenant_id, "A")).status == "processing"
        assert not db.scalars(
            select(Refund).where(Refund.tenant_id == support.tenant_id)
        ).all()
        assert not db.scalars(
            select(ExecutionJob).where(ExecutionJob.tenant_id == support.tenant_id)
        ).all()
        assert (
            db.get(ActionLedger, (support.tenant_id, "cancel2")).execution_status
            == "succeeded"
        )
        assert (
            db.get(ToolReceipt, (support.tenant_id, "cancel2")).result["status"]
            == "cancelled"
        )
        assert (
            db.scalar(
                select(AuditLog).where(
                    AuditLog.tenant_id == support.tenant_id,
                    AuditLog.request_id == "cancel2",
                    AuditLog.event_type == "approval_executed",
                )
            )
            is not None
        )


def test_ecommerce_workflow(sessions):
    exercise(sessions)


def test_ecommerce_api_and_automatic_execution(sessions):
    support, _, _, _ = setup(sessions, review=False)
    with TestClient(
        create_app(
            sessions=sessions, auth_required=False, identity=support, queued=True
        )
    ) as api:
        response = api.post(
            "/v2/actions",
            headers={"Idempotency-Key": "address"},
            json={
                "tool": "update_address",
                "arguments": {
                    "order": "A",
                    "expected_version": 1,
                    "address": "Test address",
                },
            },
        )
        assert response.status_code == 200
        assert response.json()["data"]["version"] == 2
        assert response.json()["execution_status"] == "succeeded"
        response = api.post(
            "/v2/actions",
            headers={"Idempotency-Key": "cancel"},
            json={
                "tool": "cancel_order",
                "arguments": {"order": "A", "expected_version": 2},
            },
        )
        assert response.json()["data"]["status"] == "cancelled"


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("get_order", {"order": "A", "tenant_id": "foreign"}),
        ("cancel_order", {"order": "A"}),
        ("cancel_order", {"order": "A", "expected_version": True}),
        ("update_address", {"order": "A", "expected_version": 1, "address": "\n"}),
        ("update_address", {"order": "A", "expected_version": 1, "address": "x" * 501}),
        ("get_order", {"order": "A", "actor": "admin"}),
    ],
)
def test_ecommerce_invalid_arguments(sessions, tool, arguments):
    support, _, _, _ = setup(sessions, review=False)
    result = call(sessions, support, "invalid", tool, **arguments)
    assert result.decision == "deny" and result.reason == "invalid tool arguments"
    with sessions.begin() as db:
        assert db.get(ActionLedger, (support.tenant_id, "invalid")) is None
        assert db.get(Order, (support.tenant_id, "A")).version == 1


@pytest.mark.parametrize("status", ["unknown", "shipped", "delivered", "cancelled"])
def test_noneditable_order_denied_even_before_review(sessions, status):
    support, _, _, _ = setup(sessions)
    with sessions.begin() as db:
        db.get(Order, (support.tenant_id, "A")).status = status
    assert (
        call(
            sessions, support, "cancel", "cancel_order", order="A", expected_version=1
        ).reason
        == "order not editable"
    )
    assert (
        call(
            sessions,
            support,
            "edit",
            "update_address",
            order="A",
            expected_version=1,
            address="Test",
        ).reason
        == "order not editable"
    )


def test_policy_revoked_before_review_and_rejection(sessions):
    support, reviewer, _, admin = setup(sessions)
    change = call(
        sessions,
        support,
        "address",
        "update_address",
        order="A",
        expected_version=1,
        address="Test",
    )
    cancel = call(
        sessions, support, "cancel", "cancel_order", order="A", expected_version=1
    )
    with sessions.begin() as db:
        publish_policy(db, admin, config(3, roles=["manager"]))
    assert review(sessions, reviewer, change).reason == "role"
    pending = next(
        item
        for item in list_pending_approvals(sessions, reviewer)
        if item.approval_id == change.approval_id
    )
    assert (
        reject_approval(
            sessions,
            reviewer,
            change.approval_id,
            expected_payload_hash=pending.payload_hash,
            reason="rejected",
        ).status
        == "rejected"
    )
    assert (
        cancel_approval(
            sessions, support, cancel.approval_id, reason="withdrawn"
        ).status
        == "cancelled"
    )
    with sessions.begin() as db:
        assert db.get(Order, (support.tenant_id, "A")).version == 1
        assert db.scalar(select(ToolReceipt)) is None


def test_ecommerce_rollback_on_receipt_failure(sessions):
    support, _, _, _ = setup(sessions, review=False)

    def fail(*args):
        raise RuntimeError("receipt failed")

    event.listen(ToolReceipt, "before_insert", fail)
    try:
        with pytest.raises(RuntimeError, match="receipt failed"):
            call(
                sessions,
                support,
                "change",
                "update_address",
                order="A",
                expected_version=1,
                address="Test",
            )
    finally:
        event.remove(ToolReceipt, "before_insert", fail)
    with sessions.begin() as db:
        assert db.get(Order, (support.tenant_id, "A")).version == 1
        assert db.get(ActionLedger, (support.tenant_id, "change")) is None
        assert db.scalar(select(ToolReceipt)) is None


def test_legacy_policy_does_not_enable_new_tools(sessions):
    support, _, _, _ = setup_shop(sessions)
    assert call(sessions, support, "read", "get_order", order="A").decision == "deny"


@pytest.mark.skipif(
    os.getenv("AGENTGUARD_TEST_POSTGRES") != "1", reason="requires migrated PostgreSQL"
)
def test_live_ecommerce_workflow():
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            tx = conn.begin()
            try:
                exercise(sessionmaker(conn, join_transaction_mode="create_savepoint"))
            finally:
                tx.rollback()
        with engine.connect() as conn:
            with pytest.raises(DBAPIError, match="tool_receipts is append-only"):
                conn.exec_driver_sql(
                    "UPDATE tool_receipts SET result_hash = result_hash WHERE false"
                )
            conn.rollback()
    finally:
        engine.dispose()
