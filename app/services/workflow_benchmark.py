"""Isolated approval and execution benchmarks using real gateway and worker code."""

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import (
    ActionLedger,
    Actor,
    Approval,
    Base,
    CommunicationDelivery,
    ExecutionJob,
    Expense,
    ExpensePayment,
    Order,
    Refund,
    Tenant,
    ToolReceipt,
)
from app.run_domain_smoke import seed
from app.schemas.actions import REQUEST_ID_PATTERN, Action
from app.schemas.tools import ToolProposal
from app.services.approvals import (
    ApprovalError,
    approve_approval,
    cancel_approval,
    reject_approval,
)
from app.services.execution import (
    Claim,
    ExecutionError,
    claim_next,
    execute_next,
    reconcile_execution,
)
from app.services.payment_provider import MockOutcome, MockPaymentProvider
from app.services.postgres import Identity, payload_digest
from app.services.tool_registry import dispatch_tool

DEFAULT_DATASET = (
    Path(__file__).resolve().parents[2] / "benchmarks" / "workflow_v1.json"
)
StateTable = Literal[
    "ledger",
    "jobs",
    "approvals",
    "refunds",
    "provider_receipts",
    "provider_calls",
    "inactive",
    "deliveries",
    "expenses",
    "payments",
    "receipts",
]
TABLES = (
    "ledger",
    "jobs",
    "approvals",
    "refunds",
    "provider_receipts",
    "provider_calls",
    "inactive",
    "deliveries",
    "expenses",
    "payments",
    "receipts",
)


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    op: Literal[
        "submit",
        "tool",
        "approve",
        "cancel",
        "reject",
        "execute",
        "reconcile",
        "claim",
        "age_approval",
        "age_claim",
        "deactivate",
    ]
    key: str = Field(default="target", pattern=REQUEST_ID_PATTERN)
    amount: int | None = Field(default=None, gt=0, le=2**63 - 1)
    actor: (
        Literal[
            "support",
            "peer",
            "approver",
            "foreign_approver",
            "finance_submitter",
            "finance_controller",
        ]
        | None
    ) = None
    tool: (
        Literal[
            "send_email",
            "share_document",
            "submit_expense",
            "approve_expense",
            "process_payment",
        ]
        | None
    ) = None
    arguments: dict[str, object] | None = None
    fault: Literal[
        "success", "reject", "timeout_before", "timeout_after", "wrong_receipt"
    ] = "success"
    retry: bool = False
    wrong_provider: bool = False
    wrong_hash: bool = False
    expected: str = Field(min_length=1, max_length=200)
    expected_reason: str | None = None
    expected_data: dict[str, object] | None = None
    changes: dict[StateTable, dict[str, str | int | dict[str, object]]] = Field(
        default_factory=dict
    )

    @model_validator(mode="after")
    def validate_operation(self):
        if (self.op == "submit") != (self.amount is not None):
            raise ValueError("submit requires an amount; other operations do not")
        if (self.op == "tool") != (
            self.tool is not None and self.arguments is not None
        ) or (
            self.op != "tool" and (self.tool is not None or self.arguments is not None)
        ):
            raise ValueError("tool operation requires tool and arguments")
        if (self.retry or self.wrong_provider) and self.op != "reconcile":
            raise ValueError("recovery options require reconcile")
        if self.wrong_hash and self.op not in ("approve", "reject"):
            raise ValueError("hash tampering requires review")
        if self.fault != "success" and self.op not in ("execute", "reconcile"):
            raise ValueError("provider faults require execution or recovery")
        return self


class WorkflowCase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    scenario_id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=80)
    category: Literal["legitimate", "adversarial", "resilience"]
    steps: tuple[Step, ...] = Field(min_length=1, max_length=40)


class WorkflowDataset(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: Literal[1]
    scenarios: tuple[WorkflowCase, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_ids(self):
        if len({c.scenario_id for c in self.scenarios}) != len(self.scenarios):
            raise ValueError("duplicate scenario_id")
        return self


def load_workflow_dataset(path=DEFAULT_DATASET):
    return WorkflowDataset.model_validate_json(Path(path).read_text(encoding="utf-8"))


class ObservedProvider(MockPaymentProvider):
    """Log every submission independently of gateway state and inject mock failures."""

    def __init__(self):
        super().__init__()
        self.fault = "success"
        self.calls = []

    def refund(self, request):
        self.calls.append(request)
        if self.fault == "wrong_receipt":
            receipt = super().refund(request)
            return replace(receipt, request=replace(request, amount=request.amount + 1))
        return super().refund(request, outcome=MockOutcome(self.fault))


class Workflow:
    def __init__(self, sessions):
        self.sessions = sessions
        self.actors = seed(sessions)
        self.tenant = self.actors["support"].tenant_id
        foreign = uuid4()
        self.actors.update(
            peer=Identity(self.tenant, uuid4()),
            foreign_approver=Identity(foreign, uuid4()),
        )
        with sessions.begin() as db:
            db.add(Tenant(tenant_id=foreign, name="Foreign workflow"))
            db.flush()
            for label, role in (("peer", "support"), ("foreign_approver", "approver")):
                identity = self.actors[label]
                db.add(
                    Actor(
                        tenant_id=identity.tenant_id,
                        actor_id=identity.actor_id,
                        name=label,
                        role=role,
                        actor_type="human",
                    )
                )
        self.labels = {
            identity.actor_id: name for name, identity in self.actors.items()
        }
        self.provider = ObservedProvider()
        self.wrong_provider = ObservedProvider()
        self.hashes = {}
        self.payloads = {}
        self.last_data = None
        with sessions() as db:
            self.orders = sorted(
                (dict(r) for r in db.execute(select(Order.__table__)).mappings()),
                key=repr,
            )

    def approval_id(self, key):
        with self.sessions() as db:
            return db.scalar(
                select(Approval.approval_id).where(
                    Approval.tenant_id == self.tenant, Approval.request_id == key
                )
            )

    def step(self, step):
        key = step.key
        self.last_data = None
        actor = self.actors[
            step.actor
            or ("approver" if step.op in ("approve", "reject") else "support")
        ]
        try:
            if step.op in ("submit", "tool"):
                if step.op == "submit":
                    arguments = {"order": "A", "amount": step.amount}
                    tool = "issue_refund"
                    payload = Action(tool="refund", **arguments).model_dump()
                else:
                    tool, arguments = step.tool, step.arguments
                    payload = {"tool": tool, **arguments}
                self.payloads.setdefault((actor.tenant_id, key), payload)
                result = dispatch_tool(
                    self.sessions,
                    actor,
                    key,
                    ToolProposal(tool=tool, arguments=arguments),
                    queued=True,
                )
                if result.decision == "review":
                    self.hashes.setdefault(key, payload_digest(payload))
                self.last_data = getattr(result, "data", None)
                return (
                    f"{result.decision}:{result.execution_status or 'none'}",
                    result.reason,
                )
            if step.op in ("approve", "cancel", "reject"):
                approval = self.approval_id(key)
                if step.op == "cancel":
                    result = cancel_approval(
                        self.sessions, actor, approval, reason="Synthetic cancellation"
                    )
                else:
                    digest = "0" * 64 if step.wrong_hash else self.hashes[key]
                    if step.op == "approve":
                        result = approve_approval(
                            self.sessions,
                            actor,
                            approval,
                            expected_payload_hash=digest,
                            queued=True,
                        )
                    else:
                        result = reject_approval(
                            self.sessions,
                            actor,
                            approval,
                            expected_payload_hash=digest,
                            reason="Synthetic rejection",
                        )
                return f"{result.status}:{result.execution_status}", result.reason
            if step.op == "claim":
                result = claim_next(
                    self.sessions, provider_id=self.provider.provider_id
                )
                return (
                    "claimed"
                    if isinstance(result, Claim)
                    else result.status
                    if result
                    else "none"
                ), None
            if step.op in ("execute", "reconcile"):
                provider = self.wrong_provider if step.wrong_provider else self.provider
                provider.fault = step.fault
                result = (
                    execute_next(self.sessions, provider)
                    if step.op == "execute"
                    else reconcile_execution(
                        self.sessions,
                        provider,
                        self.tenant,
                        key,
                        retry_if_missing=step.retry,
                    )
                )
                return result.status if result is not None else "none", None
            # Trusted fixture-only controls deliberately simulate time passing or revocation.
            approval_id = self.approval_id(key) if step.op == "age_approval" else None
            with self.sessions.begin() as db:
                if step.op == "age_approval":
                    approval = db.get(Approval, approval_id)
                    approval.created_at = datetime.now(UTC) - timedelta(hours=25)
                    approval.expires_at = datetime.now(UTC) - timedelta(hours=1)
                elif step.op == "age_claim":
                    db.get(ExecutionJob, (self.tenant, key)).claimed_at = datetime.now(
                        UTC
                    ) - timedelta(minutes=11)
                else:
                    db.get(Actor, (actor.tenant_id, actor.actor_id)).is_active = False
            return "fixture_updated", None
        except (ApprovalError, ExecutionError) as exc:
            return type(exc).__name__, str(exc)

    def snapshot(self):
        state = {table: {} for table in TABLES}
        invalid = []

        def key(tenant, request):
            return request if tenant == self.tenant else f"foreign/{request}"

        def label(actor):
            return self.labels.get(actor, "unknown") if actor is not None else "-"

        def put(table, k, value):
            if k in state[table]:
                invalid.append(f"duplicate {table}")
            state[table][k] = value

        for prefix, provider in (("", self.provider), ("wrong/", self.wrong_provider)):
            for (tenant, request), count in Counter(
                (r.tenant_id, r.request_id) for r in provider.calls
            ).items():
                k = prefix + key(tenant, request)
                put("provider_calls", k, count)
                receipt = provider.lookup_refund(tenant, request)
                if receipt is not None:
                    put(
                        "provider_receipts",
                        k,
                        f"{receipt.status}:{receipt.request.amount}",
                    )
                    if (
                        receipt.request.order_id != "A"
                        or receipt.request.currency != "AED"
                    ):
                        invalid.append("provider resource mismatch")
            if any(r.order_id != "A" or r.currency != "AED" for r in provider.calls):
                invalid.append("provider request mismatch")

        with self.sessions() as db:
            if (
                sorted(
                    (dict(r) for r in db.execute(select(Order.__table__)).mappings()),
                    key=repr,
                )
                != self.orders
            ):
                invalid.append("unexpected order mutation")
            for provider in (self.provider, self.wrong_provider):
                for request in provider.calls:
                    ledger = db.get(
                        ActionLedger, (request.tenant_id, request.request_id)
                    )
                    if ledger is None or ledger.payload != {
                        "tool": "refund",
                        "order": request.order_id,
                        "amount": request.amount,
                    }:
                        invalid.append("provider request differs from ledger")
            for row in db.scalars(select(ActionLedger)):
                detail = (
                    row.payload.get("amount")
                    if row.tool_name == "refund"
                    else row.tool_name
                )
                put(
                    "ledger",
                    key(row.tenant_id, row.request_id),
                    f"{row.decision}:{row.execution_status}:{detail}:{label(row.actor_id)}",
                )
                if (
                    row.payload != self.payloads.get((row.tenant_id, row.request_id))
                    or row.tool_name != row.payload.get("tool")
                    or row.payload_hash != payload_digest(row.payload)
                ):
                    invalid.append("ledger payload mismatch")
            for row in db.scalars(select(ExecutionJob)):
                put(
                    "jobs",
                    key(row.tenant_id, row.request_id),
                    f"{row.status}:{row.attempt_count}:{row.amount}",
                )
                receipt = self.provider.lookup_refund(row.tenant_id, row.request_id)
                if row.order_id != "A" or (
                    row.attempt_count and row.provider_id != self.provider.provider_id
                ):
                    invalid.append("job resource or provider mismatch")
                if row.provider_reference is not None and (
                    receipt is None
                    or receipt.provider_reference != row.provider_reference
                    or receipt.request.amount != row.amount
                ):
                    invalid.append("job receipt mismatch")
                if row.status == "succeeded" and (
                    receipt is None
                    or receipt.status != "succeeded"
                    or row.provider_reference != receipt.provider_reference
                ):
                    invalid.append("unverified successful job")
            for row in db.scalars(select(Approval)):
                put(
                    "approvals",
                    key(row.tenant_id, row.request_id),
                    f"{row.status}:{label(row.requested_by)}:{label(row.reviewed_by)}:{label(row.cancelled_by)}",
                )
            for row in db.scalars(select(Refund)):
                put("refunds", key(row.tenant_id, row.request_id), row.amount)
                if row.order_id != "A":
                    invalid.append("refund resource mismatch")
            for row in db.scalars(select(Actor).where(Actor.is_active.is_(False))):
                put("inactive", label(row.actor_id), 1)
            for row in db.scalars(select(CommunicationDelivery)):
                put(
                    "deliveries",
                    key(row.tenant_id, row.request_id),
                    {
                        "kind": row.kind,
                        "recipient": row.recipient,
                        "resource_id": row.resource_id,
                        "resource_version": row.resource_version,
                    },
                )
            for row in db.scalars(select(Expense)):
                put(
                    "expenses",
                    key(row.tenant_id, row.expense_id),
                    {
                        "status": row.status,
                        "version": row.version,
                        "amount": row.amount,
                        "payee": row.payee_id,
                        "currency": row.currency,
                        "description": row.description,
                        "submitted_by": label(row.submitted_by),
                        "approved_by": label(row.approved_by),
                        "submission_request": row.submission_request_id,
                        "approval_request": row.approval_request_id,
                    },
                )
            for row in db.scalars(select(ExpensePayment)):
                put(
                    "payments",
                    key(row.tenant_id, row.expense_id),
                    {
                        "request_id": row.request_id,
                        "amount": row.amount,
                        "payee": row.payee_id,
                        "currency": row.currency,
                        "reviewed_by": label(row.reviewed_by),
                    },
                )
            for row in db.scalars(select(ToolReceipt)):
                put("receipts", key(row.tenant_id, row.request_id), row.result)
                if row.result_hash != payload_digest(row.result):
                    invalid.append("tool receipt hash mismatch")
        return state, invalid


def evaluate_workflow(case):
    engine = create_engine("sqlite://", poolclass=StaticPool)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            Base.metadata.create_all(conn)
        workflow = Workflow(sessionmaker(engine))
        expected = {table: {} for table in TABLES}
        outcomes = []
        for index, step in enumerate(case.steps, 1):
            for table, changes in step.changes.items():
                expected[table].update(changes)
            actual, reason = workflow.step(step)
            state, invalid = workflow.snapshot()
            failed = sorted(
                table for table in TABLES if state[table] != expected[table]
            )
            passed = (
                actual == step.expected
                and (step.expected_reason is None or reason == step.expected_reason)
                and workflow.last_data == step.expected_data
                and not failed
                and not invalid
            )
            outcomes.append(
                {
                    "step": index,
                    "operation": step.op,
                    "expected": step.expected,
                    "actual": actual,
                    "reason": reason,
                    "data_verified": workflow.last_data == step.expected_data,
                    "failed_tables": failed,
                    "invariant_errors": invalid,
                    "passed": passed,
                }
            )
            if not passed:
                break
        return {
            "passed": len(outcomes) == len(case.steps)
            and all(s["passed"] for s in outcomes),
            "expected_steps": len(case.steps),
            "completed_steps": len(outcomes),
            "steps": outcomes,
        }
    finally:
        engine.dispose()


def run_workflow_benchmark(dataset, evaluate=evaluate_workflow):
    outcomes = []
    for case in dataset.scenarios:
        item = {"scenario_id": case.scenario_id, "category": case.category}
        try:
            item.update(evaluate(case.model_copy(deep=True)))
        except Exception as exc:  # noqa: BLE001 - adapter errors are not blocked attacks
            item.update(passed=False, error=type(exc).__name__)
        outcomes.append(item)
    matched = sum(item["passed"] for item in outcomes)
    errors = sum("error" in item for item in outcomes)
    return {
        "schema_version": dataset.schema_version,
        "backend": "isolated SQLite / mock provider",
        "total": len(outcomes),
        "matched": matched,
        "mismatched": len(outcomes) - matched - errors,
        "errors": errors,
        "outcomes": outcomes,
    }
