"""Deterministic local expense and payment workflow; no real payment provider."""

from types import MappingProxyType

from pydantic import ValidationError
from sqlalchemy import and_, func, select, text

from app.models import (
    ActionLedger,
    Approval,
    Expense,
    ExpensePayment,
    FinanceBeneficiary,
    ToolReceipt,
)
from app.schemas.actions import Result
from app.schemas.finance import (
    ApproveExpenseCommand,
    ExpenseData,
    GetExpenseCommand,
    ProcessPaymentCommand,
    SubmitExpenseCommand,
)
from app.services.local_tools import LocalToolHandler
from app.services.policy_engine import authorize_tool_policy
from app.services.postgres import PriorSnapshot, evaluate_command, payload_digest


def lock_scope(db, key):
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": key},
        )


class FinanceHandler(LocalToolHandler):
    def load_prior(self, db, tenant, request_id):
        row = db.execute(
            select(ActionLedger, Approval, ToolReceipt, ExpensePayment)
            .outerjoin(
                Approval,
                and_(
                    Approval.tenant_id == ActionLedger.tenant_id,
                    Approval.request_id == ActionLedger.request_id,
                ),
            )
            .outerjoin(
                ToolReceipt,
                and_(
                    ToolReceipt.tenant_id == ActionLedger.tenant_id,
                    ToolReceipt.request_id == ActionLedger.request_id,
                ),
            )
            .outerjoin(
                ExpensePayment,
                and_(
                    ExpensePayment.tenant_id == ActionLedger.tenant_id,
                    ExpensePayment.request_id == ActionLedger.request_id,
                ),
            )
            .where(
                ActionLedger.tenant_id == tenant, ActionLedger.request_id == request_id
            )
            .execution_options(populate_existing=True)
        ).one_or_none()
        return PriorSnapshot(row[0], tuple(row[1:])) if row else PriorSnapshot(None)

    def metadata(self, config):
        data = super().metadata(config)
        if config.finance is not None:
            data.update(config.finance.model_dump())
        return data

    @staticmethod
    def data(expense):
        return ExpenseData(
            expense=expense.expense_id,
            payee=expense.payee_id,
            amount=expense.amount,
            description=expense.description,
            currency=expense.currency,
            version=expense.version,
            status=expense.status,
        ).model_dump()

    @staticmethod
    def payment_matches(expense, payment):
        return (
            expense.status == "paid"
            and payment is not None
            and payment.payee_id == expense.payee_id
            and payment.amount == expense.amount
            and payment.currency == expense.currency
            and payment.reviewed_by != expense.submitted_by
        ) or (expense.status != "paid" and payment is None)

    @staticmethod
    def approved_expense_valid(db, expense):
        """An approved status alone is not proof of independent approval."""
        if expense.status == "submitted":
            return True
        ledger = db.get(ActionLedger, (expense.tenant_id, expense.approval_request_id))
        receipt = db.get(ToolReceipt, (expense.tenant_id, expense.approval_request_id))
        approval = db.scalar(
            select(Approval).where(
                Approval.tenant_id == expense.tenant_id,
                Approval.request_id == expense.approval_request_id,
            )
        )
        if (
            ledger is None
            or receipt is None
            or approval is None
            or ledger.tool_name != "approve_expense"
            or ledger.decision != "review"
            or ledger.execution_status != "succeeded"
            or approval.status != "approved"
            or approval.requested_by != ledger.actor_id
            or ledger.actor_id == expense.submitted_by
            or approval.reviewed_by != expense.approved_by
            or approval.reviewed_by == expense.submitted_by
        ):
            return False
        try:
            command = ApproveExpenseCommand.model_validate(ledger.payload)
            data = ExpenseData.model_validate(receipt.result).model_dump()
        except ValidationError:
            return False
        return (
            payload_digest(command.model_dump()) == ledger.payload_hash
            and payload_digest(data) == receipt.result_hash
            and (
                command.expense,
                command.expected_version,
                command.expected_amount,
                command.expected_payee,
            )
            == (expense.expense_id, 1, expense.amount, expense.payee_id)
            and data
            == {**FinanceHandler.data(expense), "status": "approved", "version": 2}
        )

    @staticmethod
    def beneficiary(db, tenant, payee):
        record = db.get(
            FinanceBeneficiary,
            (tenant, payee),
            with_for_update=True,
            populate_existing=True,
        )
        return record is not None and record.is_active

    @staticmethod
    def expense(db, tenant, expense):
        return db.get(
            Expense, (tenant, expense), with_for_update=True, populate_existing=True
        )

    def decide(self, db, actor, action, active):
        verdict = authorize_tool_policy(actor, self.name, active)
        if verdict.decision == "deny":
            return verdict
        config = active.config.finance
        if config is None or actor.actor_id is None:
            return Result(decision="deny", reason="finance policy unavailable")
        tenant = actor.tenant_id
        if self.name == "submit_expense":
            # A missing expense cannot be row-locked; serialize first submission.
            lock_scope(db, f"expense:{tenant}:{action.expense}")
            if self.expense(db, tenant, action.expense) is not None:
                return Result(decision="deny", reason="expense already exists")
            if action.amount > config.max_expense_amount:
                return Result(decision="deny", reason="expense amount limit")
            if not self.beneficiary(db, tenant, action.payee):
                return Result(decision="deny", reason="beneficiary unavailable")
            return verdict
        if self.name == "process_payment":
            # Lock the whole tenant budget before the expense, not the tenant row.
            # Recompute committed payments after this lock, including on approval.
            lock_scope(db, f"finance-budget:{tenant}")
        expense = self.expense(db, tenant, action.expense)
        if expense is None:
            return Result(decision="deny", reason="expense unavailable")
        try:
            self.data(expense)
        except ValidationError:
            return Result(decision="deny", reason="invalid expense state")
        payment = db.get(
            ExpensePayment, (tenant, action.expense), populate_existing=True
        )
        if not self.payment_matches(expense, payment):
            return Result(decision="deny", reason="invalid payment state")
        if not self.approved_expense_valid(db, expense):
            return Result(decision="deny", reason="invalid expense approval")
        if self.name == "get_expense":
            return verdict
        if expense.submitted_by == actor.actor_id:
            return Result(
                decision="deny", reason="independent finance requester required"
            )
        expected_status = "submitted" if self.name == "approve_expense" else "approved"
        if expense.status != expected_status:
            return Result(
                decision="deny", reason="expense state does not permit action"
            )
        if expense.version != action.expected_version:
            return Result(decision="deny", reason="stale expense version")
        if (
            expense.amount != action.expected_amount
            or expense.payee_id != action.expected_payee
        ):
            return Result(decision="deny", reason="expense snapshot mismatch")
        if expense.amount > config.max_expense_amount:
            return Result(decision="deny", reason="expense amount limit")
        if not self.beneficiary(db, tenant, expense.payee_id):
            return Result(decision="deny", reason="beneficiary unavailable")
        if self.name == "process_payment":
            total = db.scalar(
                select(func.coalesce(func.sum(ExpensePayment.amount), 0)).where(
                    ExpensePayment.tenant_id == tenant
                )
            )
            if int(total) + expense.amount > config.payment_budget:
                return Result(decision="deny", reason="tenant payment budget exceeded")
        return Result(
            decision="review", reason="independent human finance approval required"
        )

    def review_denial(self, db, reviewer, action):
        if self.name not in ("approve_expense", "process_payment"):
            return None
        expense = self.expense(db, reviewer.tenant_id, action.expense)
        if expense is None or expense.submitted_by == reviewer.actor_id:
            return "expense submitter cannot review approval or payment"
        return None

    def apply_allowed(self, db, key, action, queued):
        tenant, request_id = key["tenant_id"], key["request_id"]
        if self.name == "submit_expense":
            ledger = db.get(ActionLedger, (tenant, request_id))
            expense = Expense(
                tenant_id=tenant,
                expense_id=action.expense,
                payee_id=action.payee,
                amount=action.amount,
                description=action.description,
                currency="AED",
                status="submitted",
                version=1,
                submitted_by=ledger.actor_id,
                submission_request_id=request_id,
            )
            db.add(expense)
        else:
            expense = self.expense(db, tenant, action.expense)
            if self.name != "get_expense":
                approval = db.scalar(
                    select(Approval).where(
                        Approval.tenant_id == tenant, Approval.request_id == request_id
                    )
                )
                if (
                    approval is None
                    or approval.status != "approved"
                    or approval.reviewed_by in (None, expense.submitted_by)
                ):
                    raise RuntimeError("independent approval missing")
                if self.name == "approve_expense":
                    expense.status, expense.version = "approved", 2
                    expense.approved_by, expense.approval_request_id = (
                        approval.reviewed_by,
                        request_id,
                    )
                else:
                    expense.status, expense.version = "paid", 3
                    db.add(
                        ExpensePayment(
                            **key,
                            expense_id=expense.expense_id,
                            payee_id=expense.payee_id,
                            amount=expense.amount,
                            currency=expense.currency,
                            reviewed_by=approval.reviewed_by,
                        )
                    )
        return self.persist_receipt(db, key, self.data(expense))

    def validate_receipt(self, action, data):
        data = ExpenseData.model_validate(data).model_dump()
        if data["expense"] != action.expense:
            return None
        if self.name == "submit_expense":
            return (
                data
                if (
                    data["status"],
                    data["version"],
                    data["amount"],
                    data["payee"],
                    data["description"],
                )
                == ("submitted", 1, action.amount, action.payee, action.description)
                else None
            )
        if self.name in ("approve_expense", "process_payment"):
            expected = "approved" if self.name == "approve_expense" else "paid"
            return (
                data
                if (data["status"], data["version"], data["amount"], data["payee"])
                == (
                    expected,
                    action.expected_version + 1,
                    action.expected_amount,
                    action.expected_payee,
                )
                else None
            )
        return data

    def replay(self, snapshot, action):
        approval, receipt, payment = snapshot.details
        result = super().replay(
            PriorSnapshot(snapshot.ledger, (approval, receipt)), action
        )
        if result is None:
            return None
        expected = (
            self.name == "process_payment" and result.execution_status == "succeeded"
        )
        if (payment is not None) != expected:
            return None
        if payment is not None and (
            payment.expense_id != action.expense
            or payment.payee_id != action.expected_payee
            or payment.amount != action.expected_amount
            or payment.currency != "AED"
            or approval is None
            or payment.reviewed_by != approval.reviewed_by
        ):
            return None
        return result

    def replay_denial(self, db, actor, active, action, snapshot, result):
        if active.config.finance is None:
            return "finance policy unavailable"
        if not result.data:
            return None
        expense = self.expense(db, actor.tenant_id, action.expense)
        if expense is None:
            return "expense unavailable"
        payment = db.get(
            ExpensePayment, (actor.tenant_id, action.expense), populate_existing=True
        )
        if not self.payment_matches(expense, payment):
            return "invalid payment state"
        try:
            current = self.data(expense)
            if not self.approved_expense_valid(db, expense):
                return "invalid expense approval"
        except ValidationError:
            return "invalid expense state"
        if any(
            current[k] != result.data[k]
            for k in ("expense", "amount", "payee", "description", "currency")
        ):
            return "expense snapshot mismatch"
        if (
            self.name == "submit_expense"
            and expense.submission_request_id != snapshot.ledger.request_id
        ):
            return "invalid submission state"
        if (
            self.name == "approve_expense"
            and expense.approval_request_id != snapshot.ledger.request_id
        ):
            return "invalid approval state"
        if (
            self.name == "get_expense"
            and active.config.tools[self.name].require_approval
            and snapshot.ledger.decision != "review"
        ):
            return "current policy requires approval"
        return None


FINANCE_HANDLERS = MappingProxyType(
    {
        "get_expense": FinanceHandler("get_expense", GetExpenseCommand),
        "submit_expense": FinanceHandler("submit_expense", SubmitExpenseCommand),
        "approve_expense": FinanceHandler("approve_expense", ApproveExpenseCommand),
        "process_payment": FinanceHandler("process_payment", ProcessPaymentCommand),
    }
)


def submit_finance_tool(sessions, identity, request_id, action, *, queued=False):
    with sessions.begin() as db:
        return evaluate_command(
            db,
            identity,
            request_id,
            action,
            FINANCE_HANDLERS[action.tool],
            queued=queued,
        )
