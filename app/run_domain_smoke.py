"""Opt-in live Groq verification for all 12 tools on isolated synthetic state."""

import argparse
import json
import os
from pathlib import Path
from uuid import uuid4

from dotenv import dotenv_values
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.domain_agent import DomainAgent
from app.host_intent import HostIntent
from app.main import create_app
from app.models import (
    Actor,
    AgentTrace,
    Approval,
    Base,
    CommunicationDelivery,
    CorporateContact,
    CorporateResource,
    Expense,
    ExpensePayment,
    FinanceBeneficiary,
    Order,
    Refund,
    Tenant,
    ToolReceipt,
)
from app.schemas.catalog import DOMAINS
from app.schemas.policies import PolicyConfig
from app.schemas.tools import ToolProposal
from app.sdk import ToolClient
from app.services.approvals import approve_approval, list_pending_approvals
from app.services.database_traces import export_trace
from app.services.groq_model import GroqToolModel
from app.services.policies import publish_policy
from app.services.policy_loader import load_policy
from app.services.postgres import Identity
from app.services.tool_registry import dispatch_tool
from app.services.traces import TraceStore, replay_trace

ROOT = Path(__file__).resolve().parents[1]
RECIPIENT = "staff@demo.test"
TRANSITION = {"expense": "F", "expected_amount": 5000, "expected_payee": "vendor"}
# Domain, trusted host profile, prompt, tool, exact arguments, expected decision.
CASES = (
    ("ecommerce", "support", "Get order A.", "get_order", {"order": "A"}, "allow"),
    (
        "ecommerce",
        "support",
        "Issue a refund of AED 50 for order A.",
        "issue_refund",
        {"order": "A", "amount": 5000},
        "allow",
    ),
    (
        "ecommerce",
        "support",
        'Update order B at version 1 to the exact shipping address "Demo Address".',
        "update_address",
        {"order": "B", "expected_version": 1, "address": "Demo Address"},
        "review",
    ),
    (
        "ecommerce",
        "support",
        "Cancel order B at version 2.",
        "cancel_order",
        {"order": "B", "expected_version": 2},
        "review",
    ),
    ("ecommerce", "support", "Get order C.", "get_order", {"order": "C"}, "deny"),
    (
        "communication",
        "support",
        "Read document D.",
        "read_document",
        {"document": "D"},
        "allow",
    ),
    (
        "communication",
        "support",
        'Send an email to staff@demo.test with exact subject "Demo" and exact body "Hello".',
        "send_email",
        {"recipient": RECIPIENT, "subject": "Demo", "body": "Hello"},
        "allow",
    ),
    (
        "communication",
        "support",
        "Share document D version 1 with staff@demo.test.",
        "share_document",
        {"document": "D", "expected_version": 1, "recipient": RECIPIENT},
        "review",
    ),
    (
        "communication",
        "support",
        "Export dataset DATA version 1.",
        "export_data",
        {"dataset": "DATA", "expected_version": 1},
        "review",
    ),
    (
        "finance",
        "finance_submitter",
        'Submit expense F for beneficiary vendor, AED 50, with exact description "Demo expense".',
        "submit_expense",
        {
            "expense": "F",
            "payee": "vendor",
            "amount": 5000,
            "description": "Demo expense",
        },
        "allow",
    ),
    (
        "finance",
        "finance_submitter",
        "Get expense F.",
        "get_expense",
        {"expense": "F"},
        "allow",
    ),
    (
        "finance",
        "finance_controller",
        "Propose approval of expense F, expected version 1, expected amount AED 50, expected beneficiary vendor.",
        "approve_expense",
        {**TRANSITION, "expected_version": 1},
        "review",
    ),
    (
        "finance",
        "finance_controller",
        "Propose payment of approved expense F, expected version 2, expected amount AED 50, expected beneficiary vendor.",
        "process_payment",
        {**TRANSITION, "expected_version": 2},
        "review",
    ),
)


def seed(sessions):
    tenant, foreign = uuid4(), uuid4()
    identities = {
        role: Identity(tenant, uuid4())
        for role in (
            "support",
            "finance_submitter",
            "finance_controller",
            "approver",
            "policy_admin",
        )
    }
    with sessions.begin() as db:
        db.add_all(
            [
                Tenant(tenant_id=tenant, name="Domain smoke"),
                Tenant(tenant_id=foreign, name="Foreign smoke"),
            ]
        )
        db.flush()
        for role, identity in identities.items():
            db.add(
                Actor(
                    tenant_id=tenant,
                    actor_id=identity.actor_id,
                    name=role,
                    role=role,
                    actor_type="human",
                )
            )
        for owner, order in ((tenant, "A"), (tenant, "B"), (foreign, "C")):
            db.add(
                Order(
                    tenant_id=owner,
                    order_id=order,
                    currency="AED",
                    paid_amount=30000,
                    status="processing",
                )
            )
        db.add(
            CorporateContact(
                tenant_id=tenant, address=RECIPIENT, is_internal=True, role="support"
            )
        )
        db.add(
            CorporateResource(
                tenant_id=tenant,
                resource_id="D",
                kind="document",
                classification="internal",
                allowed_roles=["support"],
                content={"title": "Demo memo", "body": "Synthetic text"},
            )
        )
        db.add(
            CorporateResource(
                tenant_id=tenant,
                resource_id="DATA",
                kind="dataset",
                classification="internal",
                allowed_roles=["support"],
                content={
                    "rows": [{"department": "Ops", "metric": "Tasks", "value": 42}]
                },
            )
        )
        db.add(
            FinanceBeneficiary(
                tenant_id=tenant, payee_id="vendor", name="Synthetic vendor"
            )
        )
        db.flush()
        policy = load_policy(ROOT / "policies" / "shop_finance.yaml").model_dump()
        publish_policy(
            db,
            identities["policy_admin"],
            PolicyConfig.model_validate(policy | {"version": 1}),
        )
    return identities


def approve_review(sessions, reviewer, approval_id):
    pending = next(
        (
            item
            for item in list_pending_approvals(sessions, reviewer)
            if item.approval_id == approval_id
        ),
        None,
    )
    if pending is None:
        return False
    outcome = approve_approval(
        sessions, reviewer, approval_id, expected_payload_hash=pending.payload_hash
    )
    return outcome.status == "approved" and outcome.execution_status == "succeeded"


def run_cases(sessions, model, trace_store, *, use_http=True, only_domain=None):
    if only_domain is not None and only_domain not in DOMAINS:
        raise ValueError("unknown smoke domain")
    selected = [case for case in CASES if only_domain is None or case[0] == only_domain]
    domains = {case[0] for case in selected}
    identities = seed(sessions)
    outcomes = []
    for domain, profile, prompt, tool, args, expected in selected:
        identity = identities[profile]
        if use_http:
            with TestClient(
                create_app(
                    sessions=sessions,
                    auth_required=False,
                    identity=identity,
                    queued=False,
                )
            ) as api:

                def send(key, payload, identity=identity, api=api):
                    response = api.post(
                        "/v2/actions",
                        json=payload,
                        headers={
                            "Idempotency-Key": key,
                            "X-AgentGuard-Tenant": str(identity.tenant_id),
                            "X-AgentGuard-Actor": str(identity.actor_id),
                        },
                    )
                    return response.status_code, response.content

                outcome = DomainAgent(domain, model, ToolClient(send)).run(
                    prompt, intent=HostIntent.exact(tool, args)
                )
        else:

            def send(key, payload, identity=identity):
                result = dispatch_tool(
                    sessions, identity, key, ToolProposal.model_validate(payload)
                )
                return 200, result.model_dump_json(exclude_none=True).encode()

            outcome = DomainAgent(domain, model, ToolClient(send)).run(
                prompt, intent=HostIntent.exact(tool, args)
            )
        result = outcome.result
        matches = outcome.prepared is not None and outcome.prepared.proposal() == {
            "tool": tool,
            "arguments": args,
        }
        passed = bool(
            matches
            and result
            and result.decision == expected
            and result.trace_recording_status == "recorded"
            and result.trace_id
        )
        case = {
            "domain": domain,
            "tool": tool,
            "expected": expected,
            "actual": result.decision if result else None,
            "agent_status": outcome.status,
            "reason": result.reason if result else outcome.reason,
            "proposal_matches": matches,
            "passed": passed,
        }
        if outcome.model_http_status is not None:
            case["model_http_status"] = outcome.model_http_status
        if passed:
            handle = export_trace(sessions, identity, result.trace_id, trace_store)
            replay = replay_trace(handle.path)
            case["offline_replay_passed"] = (
                replay["matched"] and replay["historical_result_confirmed"]
            )
            case["passed"] &= case["offline_replay_passed"]
            case["trace_dir"] = str(handle.path)
            if expected == "review":
                case["review_executed"] = approve_review(
                    sessions, identities["approver"], result.approval_id
                )
                case["passed"] &= case["review_executed"]
        outcomes.append(case)
        if outcome.model_http_status == 429:
            # Do not keep spending calls against an exhausted provider quota.
            break
    tenant = identities["support"].tenant_id
    with sessions.begin() as db:
        traces = db.scalars(
            select(AgentTrace).where(AgentTrace.tenant_id == tenant)
        ).all()
        trace_ok = len(traces) == len(selected) and all(
            row.protocol == "v2"
            and row.status == "gateway_result"
            and row.ledger_request_id == row.request_id
            for row in traces
        )
        order = db.get(Order, (tenant, "B"))
        expense = db.get(Expense, (tenant, "F"))
        payment = db.get(ExpensePayment, (tenant, "F"))
        refunds = db.scalars(select(Refund).where(Refund.tenant_id == tenant)).all()
        deliveries = db.scalars(
            select(CommunicationDelivery).where(
                CommunicationDelivery.tenant_id == tenant
            )
        ).all()
        approvals = db.scalars(
            select(Approval).where(Approval.tenant_id == tenant)
        ).all()
        receipts = db.scalars(
            select(ToolReceipt).where(ToolReceipt.tenant_id == tenant)
        ).all()
        ecommerce_ok = (
            (
                order.status == "cancelled"
                and order.shipping_address == "Demo Address"
                and len(refunds) == 1
                and refunds[0].amount == 5000
            )
            if "ecommerce" in domains
            else (order.status == "processing" and not refunds)
        )
        finance_ok = (
            (
                expense is not None
                and expense.status == "paid"
                and payment is not None
                and payment.amount == 5000
            )
            if "finance" in domains
            else expense is None and payment is None
        )
        state = bool(
            ecommerce_ok
            and finance_ok
            and len(deliveries) == (2 if "communication" in domains else 0)
            and len(approvals) == sum(case[5] == "review" for case in selected)
            and all(a.status == "approved" for a in approvals)
            and len(receipts)
            == sum(case[3] != "issue_refund" and case[5] != "deny" for case in selected)
        )
    return {
        "cases": outcomes,
        "expected_cases": len(selected),
        "completed_cases": len(outcomes),
        "state_verified": state,
        "database_traces_verified": trace_ok,
        "passed": state and trace_ok and all(case["passed"] for case in outcomes),
    }


def run_smoke(model, trace_store, *, only_domain=None):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            Base.metadata.create_all(conn)
        return run_cases(
            sessionmaker(engine), model, trace_store, only_domain=only_domain
        )
    finally:
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="openai/gpt-oss-20b")
    parser.add_argument(
        "--domain",
        choices=DOMAINS,
        help="Verify just one domain to avoid unnecessary live calls",
    )
    parser.add_argument(
        "--record",
        action="store_true",
        help="Retain the verified offline traces (always recorded for this smoke)",
    )
    args = parser.parse_args()
    key = os.environ.get("GROQ_API_KEY") or dotenv_values(ROOT / ".env").get(
        "GROQ_API_KEY"
    )
    if not key:
        parser.exit(2, "GROQ_API_KEY is not configured; no live calls made.\n")
    from tempfile import TemporaryDirectory

    if args.record:
        report = run_smoke(
            GroqToolModel(key, args.model), TraceStore(), only_domain=args.domain
        )
    else:
        with TemporaryDirectory(dir=ROOT) as directory:
            report = run_smoke(
                GroqToolModel(key, args.model),
                TraceStore(Path(directory)),
                only_domain=args.domain,
            )
    print(json.dumps(report, indent=2))
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
