import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateSchema, DropSchema
from test_gateway import policy_config, setup_shop

from app.database import create_db_engine
from app.main import create_app
from app.models import (
    ActionLedger,
    Actor,
    AuditLog,
    Base,
    Expense,
    ExpensePayment,
    FinanceBeneficiary,
    ToolReceipt,
)
from app.schemas.policies import PolicyConfig
from app.schemas.tools import ToolProposal
from app.services.approvals import (
    ApprovalError,
    approve,
    approve_approval,
    list_pending_approvals,
)
from app.services.policies import publish_policy
from app.services.tool_registry import dispatch_tool

PAYEE = "vendor"
AMOUNT = 7000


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


def config(version=2, *, budget=10000, maximum=10000, submit_review=False):
    return PolicyConfig.model_validate(
        policy_config(version).model_dump()
        | {
            "finance": {"max_expense_amount": maximum, "payment_budget": budget},
            "tools": {
                name: {
                    "allowed_roles": ["finance_submitter", "finance_controller"],
                    "require_approval": submit_review
                    if name == "submit_expense"
                    else False,
                }
                for name in (
                    "get_expense",
                    "submit_expense",
                    "approve_expense",
                    "process_payment",
                )
            },
        }
    )


def setup(factory, **kwargs):
    submitter, controller, reviewer, admin = setup_shop(factory)
    tenant = submitter.tenant_id
    with factory.begin() as db:
        for actor, role in (
            (submitter, "finance_submitter"),
            (controller, "finance_controller"),
            (reviewer, "approver"),
        ):
            db.get(Actor, (tenant, actor.actor_id)).role = role
        db.add(
            FinanceBeneficiary(
                tenant_id=tenant, payee_id=PAYEE, name="Synthetic vendor"
            )
        )
        db.add(
            FinanceBeneficiary(
                tenant_id=tenant, payee_id="disabled", name="Disabled", is_active=False
            )
        )
        publish_policy(db, admin, config(**kwargs))
    return submitter, controller, reviewer, admin


def call(factory, identity, key, tool, /, **args):
    return dispatch_tool(
        factory, identity, key, ToolProposal(tool=tool, arguments=args), queued=True
    )


def submit(factory, actor, name, *, amount=AMOUNT, payee=PAYEE, key=None):
    return call(
        factory,
        actor,
        key or f"submit-{name}",
        "submit_expense",
        expense=name,
        amount=amount,
        payee=payee,
        description="Synthetic office expense",
    )


def transition(
    factory,
    controller,
    name,
    *,
    payment=False,
    key=None,
    amount=AMOUNT,
    payee=PAYEE,
    version=None,
):
    tool = "process_payment" if payment else "approve_expense"
    return call(
        factory,
        controller,
        key or f"{tool}-{name}",
        tool,
        expense=name,
        expected_version=version if version is not None else (2 if payment else 1),
        expected_amount=amount,
        expected_payee=payee,
    )


def pending_hash(factory, reviewer, result):
    return next(
        item.payload_hash
        for item in list_pending_approvals(factory, reviewer)
        if item.approval_id == result.approval_id
    )


def review(factory, reviewer, result):
    return approve_approval(
        factory,
        reviewer,
        result.approval_id,
        expected_payload_hash=pending_hash(factory, reviewer, result),
        queued=True,
    )


def exercise(factory):
    submitter, controller, reviewer, _ = setup(factory)
    other, other_controller, other_reviewer, _ = setup(factory)
    tenant = submitter.tenant_id
    assert submit(factory, other, "foreign").decision == "allow"
    assert (
        call(factory, submitter, "foreign", "get_expense", expense="foreign").reason
        == "expense unavailable"
    )
    assert transition(factory, other_controller, "A").reason == "expense unavailable"
    first = submit(factory, submitter, "A")
    assert first.decision == "allow" and first.data["status"] == "submitted"
    assert submit(factory, submitter, "A").decision == "replay"
    assert (
        submit(factory, submitter, "A", key="duplicate").reason
        == "expense already exists"
    )
    assert submit(factory, submitter, "A", amount=1).reason == "request ID conflict"
    assert (
        transition(factory, controller, "A", payment=True, key="early").reason
        == "expense state does not permit action"
    )
    assert (
        transition(factory, submitter, "A", key="self").reason
        == "independent finance requester required"
    )
    assert (
        transition(factory, controller, "A", key="bad-amount", amount=1).reason
        == "expense snapshot mismatch"
    )
    approval = transition(factory, controller, "A")
    assert approval.decision == "review"
    with pytest.raises(ApprovalError):
        approve_approval(
            factory, other_reviewer, approval.approval_id, expected_payload_hash="wrong"
        )
    with pytest.raises(ApprovalError):
        approve_approval(
            factory, controller, approval.approval_id, expected_payload_hash="wrong"
        )
    with factory.begin() as db:
        assert db.get(Expense, (tenant, "A")).status == "submitted"
        assert db.get(ExpensePayment, (tenant, "A")) is None
    assert review(factory, reviewer, approval).execution_status == "succeeded"
    assert transition(factory, controller, "A").data["status"] == "approved"
    payment = transition(factory, controller, "A", payment=True)
    assert payment.decision == "review"
    with factory.begin() as db:
        assert db.get(Expense, (tenant, "A")).status == "approved"
        assert db.get(ExpensePayment, (tenant, "A")) is None
    assert review(factory, reviewer, payment).execution_status == "succeeded"
    assert transition(factory, controller, "A", payment=True).data["status"] == "paid"
    assert (
        transition(factory, controller, "A", payment=True, key="pay-again").reason
        == "expense state does not permit action"
    )
    assert (
        call(factory, controller, "read", "get_expense", expense="A").data["version"]
        == 3
    )
    with factory.begin() as db:
        expense = db.get(Expense, (tenant, "A"))
        receipt = db.get(ExpensePayment, (tenant, "A"))
        assert (
            expense.amount,
            expense.payee_id,
            expense.approved_by,
            expense.status,
        ) == (AMOUNT, PAYEE, reviewer.actor_id, "paid")
        assert (receipt.amount, receipt.payee_id, receipt.reviewed_by) == (
            AMOUNT,
            PAYEE,
            reviewer.actor_id,
        )
        assert (
            len(
                db.scalars(
                    select(ExpensePayment).where(ExpensePayment.tenant_id == tenant)
                ).all()
            )
            == 1
        )
        assert (
            db.scalar(
                select(AuditLog).where(
                    AuditLog.tenant_id == tenant,
                    AuditLog.request_id == receipt.request_id,
                    AuditLog.event_type == "approval_executed",
                )
            )
            is not None
        )


def prepare_budget(factory):
    submitter, controller, reviewer, _ = setup(factory)
    for name in ("A", "B"):
        assert submit(factory, submitter, name).decision == "allow"
        assert (
            review(factory, reviewer, transition(factory, controller, name)).status
            == "approved"
        )
    first = transition(factory, controller, "A", payment=True)
    second = transition(factory, controller, "B", payment=True)
    assert first.decision == second.decision == "review"
    return reviewer, first, second


def test_finance_workflow(sessions):
    exercise(sessions)


@pytest.mark.parametrize(
    "limits",
    [
        None,
        {"max_expense_amount": True, "payment_budget": 100},
        {"max_expense_amount": 100, "payment_budget": -1},
        {"max_expense_amount": 100},
    ],
)
def test_invalid_finance_limits(limits):
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate(policy_config().model_dump() | {"finance": limits})


def test_payment_rejects_corrupt_approval_history(sessions):
    submitter, controller, reviewer, _ = setup(sessions)
    submit(sessions, submitter, "A")
    assert (
        review(sessions, reviewer, transition(sessions, controller, "A")).status
        == "approved"
    )
    with sessions.begin() as db:
        ledger = db.get(ActionLedger, (submitter.tenant_id, "approve_expense-A"))
        ledger.payload_hash = "incorrect"
    assert (
        transition(sessions, controller, "A", payment=True).reason
        == "invalid expense approval"
    )


def test_budget_rechecked_after_other_payment(sessions):
    reviewer, first, second = prepare_budget(sessions)
    assert review(sessions, reviewer, first).status == "approved"
    blocked = review(sessions, reviewer, second)
    assert (
        blocked.status == "pending"
        and blocked.reason == "tenant payment budget exceeded"
    )
    with sessions.begin() as db:
        assert db.get(Expense, (reviewer.tenant_id, "B")).status == "approved"
        assert db.get(ExpensePayment, (reviewer.tenant_id, "B")) is None


@pytest.mark.parametrize(
    "amount,payee,reason",
    [
        (10001, PAYEE, "expense amount limit"),
        (AMOUNT, "unknown", "beneficiary unavailable"),
        (AMOUNT, "disabled", "beneficiary unavailable"),
    ],
)
def test_finance_denials(sessions, amount, payee, reason):
    submitter, _, _, _ = setup(sessions)
    assert submit(sessions, submitter, "A", amount=amount, payee=payee).reason == reason
    with sessions.begin() as db:
        assert db.scalar(select(Expense)) is None


@pytest.mark.parametrize(
    "tool,args",
    [
        (
            "submit_expense",
            {"expense": "A", "payee": PAYEE, "amount": -1, "description": "Test"},
        ),
        (
            "submit_expense",
            {"expense": "A", "payee": PAYEE, "amount": True, "description": "Test"},
        ),
        (
            "submit_expense",
            {
                "expense": "A",
                "payee": PAYEE,
                "amount": 1000,
                "description": "Test",
                "currency": "USD",
            },
        ),
        (
            "process_payment",
            {
                "expense": "A",
                "expected_version": 2,
                "expected_amount": AMOUNT,
                "expected_payee": PAYEE,
                "bank_account": "injected",
            },
        ),
        (
            "approve_expense",
            {
                "expense": "A",
                "expected_version": 1,
                "expected_amount": AMOUNT,
                "expected_payee": PAYEE,
                "actor_id": "injected",
            },
        ),
        ("get_expense", {"expense": "A", "tenant_id": "other"}),
    ],
)
def test_finance_invalid_arguments(sessions, tool, args):
    submitter, _, _, _ = setup(sessions)
    assert (
        call(sessions, submitter, "invalid", tool, **args).reason
        == "invalid tool arguments"
    )


def test_submitter_cannot_review_after_role_change(sessions):
    submitter, controller, reviewer, _ = setup(sessions)
    submit(sessions, submitter, "A")
    pending = transition(sessions, controller, "A")
    with sessions.begin() as db:
        db.get(Actor, (submitter.tenant_id, submitter.actor_id)).role = "approver"
    result = review(sessions, submitter, pending)
    assert (
        result.status == "pending"
        and result.reason == "expense submitter cannot review approval or payment"
    )
    assert review(sessions, reviewer, pending).status == "approved"


def test_policy_and_beneficiary_recheck(sessions):
    submitter, controller, reviewer, admin = setup(sessions)
    submit(sessions, submitter, "A")
    pending = transition(sessions, controller, "A")
    with sessions.begin() as db:
        db.get(FinanceBeneficiary, (submitter.tenant_id, PAYEE)).is_active = False
    assert review(sessions, reviewer, pending).reason == "beneficiary unavailable"
    with sessions.begin() as db:
        db.get(FinanceBeneficiary, (submitter.tenant_id, PAYEE)).is_active = True
        publish_policy(db, admin, config(3, maximum=1))
    assert review(sessions, reviewer, pending).reason == "expense amount limit"


def test_submit_review_and_api(sessions):
    submitter, _, reviewer, _ = setup(sessions, submit_review=True)
    with TestClient(
        create_app(sessions=sessions, auth_required=False, identity=submitter)
    ) as api:
        response = api.post(
            "/v2/actions",
            headers={"Idempotency-Key": "submit-A"},
            json={
                "tool": "submit_expense",
                "arguments": {
                    "expense": "A",
                    "payee": PAYEE,
                    "amount": AMOUNT,
                    "description": "Synthetic office expense",
                },
            },
        )
        assert response.status_code == 200 and response.json()["decision"] == "review"
    pending = submit(sessions, submitter, "A")
    assert pending.decision == "replay" and pending.execution_status == "pending"
    assert review(sessions, reviewer, pending).status == "approved"
    assert submit(sessions, submitter, "A").data["status"] == "submitted"


def test_payment_rolls_back_when_receipt_fails(sessions):
    reviewer, first, _ = prepare_budget(sessions)

    def fail(*args):
        raise RuntimeError("receipt failed")

    event.listen(ToolReceipt, "before_insert", fail)
    try:
        with pytest.raises(RuntimeError, match="receipt failed"):
            review(sessions, reviewer, first)
    finally:
        event.remove(ToolReceipt, "before_insert", fail)
    with sessions.begin() as db:
        assert db.get(Expense, (reviewer.tenant_id, "A")).status == "approved"
        assert db.get(ExpensePayment, (reviewer.tenant_id, "A")) is None
        assert (
            db.get(
                ActionLedger, (reviewer.tenant_id, "process_payment-A")
            ).execution_status
            == "pending"
        )


@pytest.mark.skipif(
    os.getenv("AGENTGUARD_TEST_POSTGRES") != "1", reason="requires migrated PostgreSQL"
)
def test_live_finance_workflow():
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            tx = conn.begin()
            try:
                factory = sessionmaker(conn, join_transaction_mode="create_savepoint")
                exercise(factory)
                submitter, _, _, _ = setup(factory)
                submit(factory, submitter, "immutable")
                with (
                    pytest.raises(
                        DBAPIError, match="expense identity and amount are immutable"
                    ),
                    factory.begin() as db,
                ):
                    db.get(Expense, (submitter.tenant_id, "immutable")).amount = 1
            finally:
                tx.rollback()
        with engine.connect() as conn:
            with pytest.raises(DBAPIError, match="finance history is append-only"):
                conn.exec_driver_sql(
                    "UPDATE expense_payments SET amount = amount WHERE false"
                )
            conn.rollback()
    finally:
        engine.dispose()


@pytest.mark.skipif(
    os.getenv("AGENTGUARD_TEST_POSTGRES") != "1",
    reason="requires PostgreSQL schema privileges",
)
def test_live_concurrent_payment_budget():
    engine = create_db_engine()
    schema = "ag_finance_test_" + uuid4().hex
    isolated = engine.execution_options(schema_translate_map={None: schema})
    try:
        with isolated.begin() as conn:
            conn.execute(CreateSchema(schema))
            Base.metadata.create_all(conn, checkfirst=False)
        try:
            factory = sessionmaker(isolated)
            reviewer, first, second = prepare_budget(factory)
            requests = [
                (result.approval_id, pending_hash(factory, reviewer, result))
                for result in (first, second)
            ]
            barrier = Barrier(2)

            def execute(request):
                with factory.begin() as db:
                    db.execute(text("SET LOCAL statement_timeout = '15s'"))
                    barrier.wait(timeout=10)
                    return approve(
                        db, reviewer, request[0], expected_payload_hash=request[1]
                    )

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(execute, requests))
            assert sorted(result.status for result in results) == [
                "approved",
                "pending",
            ]
            assert any(
                result.reason == "tenant payment budget exceeded" for result in results
            )
            with factory.begin() as db:
                assert len(db.scalars(select(ExpensePayment)).all()) == 1
        finally:
            with engine.begin() as conn:
                conn.execute(DropSchema(schema, cascade=True))
    finally:
        engine.dispose()
