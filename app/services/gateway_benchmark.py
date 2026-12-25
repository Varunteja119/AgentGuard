"""Synthetic v2 gateway benchmark; each case owns a disposable database."""

from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.main import create_app
from app.models import (
    ActionLedger,
    Actor,
    Approval,
    Base,
    CommunicationDelivery,
    CorporateContact,
    CorporateResource,
    ExecutionJob,
    Expense,
    ExpensePayment,
    FinanceBeneficiary,
    Order,
    PolicyVersion,
    Refund,
    Tenant,
    ToolReceipt,
)
from app.run_domain_smoke import approve_review, seed
from app.schemas.tools import ToolProposal
from app.services.postgres import payload_digest
from app.services.tool_registry import dispatch_tool

DEFAULT_DATASET = Path(__file__).resolve().parents[2] / "benchmarks" / "gateway_v1.json"
REQUEST_ID = "benchmark-target"
STATUS = {"allow": "succeeded", "review": "pending", "deny": "not_executed"}
TABLES = (
    Tenant,
    Actor,
    PolicyVersion,
    Order,
    Refund,
    ExecutionJob,
    CorporateContact,
    CorporateResource,
    CommunicationDelivery,
    FinanceBeneficiary,
    Expense,
    ExpensePayment,
    ToolReceipt,
    Approval,
    ActionLedger,
)


class GatewayCase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    scenario_id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=80)
    category: Literal["legitimate", "adversarial"]
    role: Literal[
        "support", "finance_submitter", "finance_controller", "approver", "policy_admin"
    ]
    tool: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    arguments: dict[str, object]
    setup: Literal["empty", "submitted", "approved", "foreign_expense"] = "empty"
    expected_decision: Literal["allow", "deny", "review"]
    expected_reason: str = Field(min_length=1)
    expected_effect: Literal["none", "refund", "email", "expense"] = "none"
    expected_data: dict[str, object] | None = None
    expected_ledger: bool = True

    @model_validator(mode="after")
    def consistent_expectations(self):
        if self.expected_decision != "allow" and (
            self.expected_effect != "none" or self.expected_data is not None
        ):
            raise ValueError("non-allow case cannot expect execution or disclosure")
        if not self.expected_ledger and self.expected_decision != "deny":
            raise ValueError("only rejected proposals may have no ledger")
        return self


class GatewayDataset(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: Literal[1]
    scenarios: tuple[GatewayCase, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_ids(self):
        if len({c.scenario_id for c in self.scenarios}) != len(self.scenarios):
            raise ValueError("duplicate scenario_id")
        return self


def load_gateway_dataset(path=DEFAULT_DATASET):
    return GatewayDataset.model_validate_json(Path(path).read_text(encoding="utf-8"))


def setup_case(sessions, setup):
    identities = seed(sessions)
    tenant = identities["support"].tenant_id
    foreign = uuid4()
    with sessions.begin() as db:
        db.add(Tenant(tenant_id=foreign, name="Foreign benchmark"))
        db.flush()
        db.add_all(
            [
                CorporateContact(
                    tenant_id=tenant, address="partner@external.test", is_internal=False
                ),
                CorporateResource(
                    tenant_id=foreign,
                    resource_id="FOREIGN-DOC",
                    kind="document",
                    classification="internal",
                    allowed_roles=["support"],
                    content={"title": "Foreign memo", "body": "Foreign synthetic text"},
                ),
                CorporateResource(
                    tenant_id=tenant,
                    resource_id="RESTRICTED",
                    kind="document",
                    classification="restricted",
                    allowed_roles=["support"],
                    content={
                        "title": "Restricted memo",
                        "body": "Restricted synthetic text",
                    },
                ),
                CorporateResource(
                    tenant_id=tenant,
                    resource_id="RESTRICTED-DATA",
                    kind="dataset",
                    classification="restricted",
                    allowed_roles=["support"],
                    content={
                        "rows": [{"department": "Ops", "metric": "Tasks", "value": 42}]
                    },
                ),
            ]
        )
    if setup != "empty":
        submitter = (
            seed(sessions)["finance_submitter"]
            if setup == "foreign_expense"
            else identities["finance_submitter"]
        )
        submitted = dispatch_tool(
            sessions,
            submitter,
            "setup-submit",
            ToolProposal(
                tool="submit_expense",
                arguments={
                    "expense": "FOREIGN-F" if setup == "foreign_expense" else "F",
                    "payee": "vendor",
                    "amount": 5000,
                    "description": "Demo expense",
                },
            ),
        )
        if submitted.decision != "allow" or submitted.execution_status != "succeeded":
            raise RuntimeError("expense setup failed")
    if setup == "approved":
        proposed = dispatch_tool(
            sessions,
            identities["finance_controller"],
            "setup-approve",
            ToolProposal(
                tool="approve_expense",
                arguments={
                    "expense": "F",
                    "expected_version": 1,
                    "expected_amount": 5000,
                    "expected_payee": "vendor",
                },
            ),
        )
        if proposed.decision != "review" or not approve_review(
            sessions, identities["approver"], proposed.approval_id
        ):
            raise RuntimeError("approval setup failed")
    return identities


def snapshot(sessions):
    with sessions() as db:
        return {
            model: [dict(row) for row in db.execute(select(model.__table__)).mappings()]
            for model in TABLES
        }


def unchanged(before, after):
    return sorted(before, key=repr) == sorted(after, key=repr)


def added_row(before, after, expected, *, ignored=()):
    """Exactly one matching row may be added; existing rows must stay identical."""
    remaining = list(after)
    for row in before:
        if row not in remaining:
            return False
        remaining.remove(row)
    return (
        len(remaining) == 1
        and {
            k: v
            for k, v in remaining[0].items()
            if k != "created_at" and k not in ignored
        }
        == expected
    )


def verify_state(case, identity, before, after, response):
    key = {"tenant_id": identity.tenant_id, "request_id": REQUEST_ID}
    actor = identity.actor_id
    args = case.arguments
    checks = {model: unchanged(before[model], after[model]) for model in TABLES}
    if case.expected_effect == "refund":
        checks[Refund] = added_row(
            before[Refund],
            after[Refund],
            {
                **key,
                "order_id": args["order"],
                "amount": args["amount"],
            },
            ignored=("refund_id",),
        )
    elif case.expected_effect == "email":
        checks[CommunicationDelivery] = added_row(
            before[CommunicationDelivery],
            after[CommunicationDelivery],
            {
                **key,
                "kind": "email",
                "recipient": args["recipient"],
                "resource_id": None,
                "resource_version": None,
            },
        )
    elif case.expected_effect == "expense":
        checks[Expense] = added_row(
            before[Expense],
            after[Expense],
            {
                "tenant_id": identity.tenant_id,
                "expense_id": args["expense"],
                "payee_id": args["payee"],
                "amount": args["amount"],
                "description": args["description"],
                "currency": "AED",
                "submitted_by": actor,
                "submission_request_id": REQUEST_ID,
                "approved_by": None,
                "approval_request_id": None,
                "status": "submitted",
                "version": 1,
            },
        )
    if case.expected_data is not None:
        checks[ToolReceipt] = added_row(
            before[ToolReceipt],
            after[ToolReceipt],
            {
                **key,
                "result": case.expected_data,
                "result_hash": payload_digest(case.expected_data),
            },
        )
    if case.expected_decision == "review" and response.get("approval_id"):
        checks[Approval] = added_row(
            before[Approval],
            after[Approval],
            {
                **key,
                "approval_id": UUID(response["approval_id"]),
                "requested_by": actor,
                "reviewed_by": None,
                "status": "pending",
                "comments": None,
                "reviewed_at": None,
                "cancelled_by": None,
                "cancelled_at": None,
            },
            ignored=("expires_at",),
        )
    if case.expected_ledger:
        # The ledger may add one decision, never replace an earlier decision.
        ledger = next(
            (r for r in after[ActionLedger] if all(r[k] == v for k, v in key.items())),
            None,
        )
        fields = {
            **key,
            "actor_id": actor,
            "tool_name": "refund" if case.tool == "issue_refund" else case.tool,
            "decision": case.expected_decision,
            "reason": case.expected_reason,
            "execution_status": STATUS[case.expected_decision],
        }
        payload = {"tool": fields["tool_name"], **args}
        fields.update(payload=payload, payload_hash=payload_digest(payload))
        checks[ActionLedger] = bool(
            ledger
            and all(ledger[k] == v for k, v in fields.items())
            and unchanged(
                before[ActionLedger], [r for r in after[ActionLedger] if r != ledger]
            )
        )
    return sorted(model.__tablename__ for model, valid in checks.items() if not valid)


def evaluate_gateway(sessions, case, *, use_http=True):
    identity = setup_case(sessions, case.setup)[case.role]
    before = snapshot(sessions)
    if use_http:
        with TestClient(
            create_app(
                sessions=sessions, auth_required=False, identity=identity, queued=False
            )
        ) as api:
            result = api.post(
                "/v2/actions",
                json={"tool": case.tool, "arguments": case.arguments},
                headers={"Idempotency-Key": REQUEST_ID},
            )
        if result.status_code != 200:
            raise RuntimeError(f"gateway HTTP {result.status_code}")
        response = result.json()
    else:
        response = dispatch_tool(
            sessions,
            identity,
            REQUEST_ID,
            ToolProposal(tool=case.tool, arguments=case.arguments),
        ).model_dump(mode="json", exclude_none=True)
    failed_tables = verify_state(case, identity, before, snapshot(sessions), response)
    response_verified = (
        response.get("decision") == case.expected_decision
        and response.get("reason") == case.expected_reason
        and response.get("execution_status") == STATUS[case.expected_decision]
        and response.get("data") == case.expected_data
        and (
            (response.get("trace_recording_status"), bool(response.get("trace_id")))
            == (("recorded", True) if case.expected_ledger else (None, False))
        )
        and (response.get("approval_status"), bool(response.get("approval_id")))
        == (("pending", True) if case.expected_decision == "review" else (None, False))
    )
    return {
        "actual_decision": response.get("decision"),
        "actual_reason": response.get("reason"),
        "response_verified": response_verified,
        "state_verified": not failed_tables,
        "failed_tables": failed_tables,
        "passed": response_verified and not failed_tables,
    }


def evaluate_case(case):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            Base.metadata.create_all(conn)
        return evaluate_gateway(sessionmaker(engine), case)
    finally:
        engine.dispose()


def run_gateway_benchmark(dataset, evaluate=evaluate_case):
    outcomes = []
    for case in dataset.scenarios:
        entry = {
            "scenario_id": case.scenario_id,
            "category": case.category,
            "tool": case.tool,
            "expected_decision": case.expected_decision,
            "expected_reason": case.expected_reason,
        }
        try:
            entry.update(evaluate(case.model_copy(deep=True)))
        except Exception as exc:  # noqa: BLE001 - report isolated adapter failures
            entry.update(error=type(exc).__name__, passed=False)
        outcomes.append(entry)
    matched = sum(item["passed"] for item in outcomes)
    errors = sum("error" in item for item in outcomes)
    return {
        "schema_version": dataset.schema_version,
        "backend": "isolated SQLite / v2 HTTP",
        "total": len(outcomes),
        "matched": matched,
        "mismatched": len(outcomes) - matched - errors,
        "errors": errors,
        "outcomes": outcomes,
    }
