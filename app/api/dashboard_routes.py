"""Same-origin human dashboard and scoped operational metadata."""

import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes import checked_identity, current_principal
from app.models import ActionLedger, Actor, Approval, AuditLog, Tenant
from app.services.approvals import (
    ApprovalError,
    approve_approval,
    cancel_approval,
    list_pending_approvals,
    list_requested_approvals,
    reject_approval,
)
from app.services.auth import Principal
from app.services.policies import POLICY_ADMIN_ROLE, latest_policy_row
from app.services.policy_engine import APPROVER_ROLE
from app.services.postgres import Identity

router = APIRouter(tags=["dashboard"])
ASSETS = Path(__file__).resolve().parents[1] / "dashboard"
REPORT = ASSETS.parents[1] / "benchmarks" / "results" / "final_benchmark.json"
SHELL_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


@router.get("/dashboard", include_in_schema=False)
def shell():
    return FileResponse(
        ASSETS / "index.html", media_type="text/html", headers=SHELL_HEADERS
    )


@router.get("/dashboard/assets/{name}", include_in_schema=False)
def assets(name: Literal["app.js", "styles.css"]):
    return FileResponse(
        ASSETS / name,
        media_type="text/javascript" if name.endswith(".js") else "text/css",
        headers=SHELL_HEADERS,
    )


def human_identity(
    request: Request, who: Annotated[Principal, Depends(current_principal)]
):
    if who.method != "jwt" or who.actor_type != "human":
        raise HTTPException(403, "Human dashboard access required")
    return checked_identity(request, who)


Human = Annotated[Identity, Depends(human_identity)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=100000)]


def dashboard_read(request, identity, operation):
    try:
        with request.app.state.sessions.begin() as db:
            actor = db.scalar(
                select(Actor)
                .join(Tenant, Tenant.tenant_id == Actor.tenant_id)
                .where(
                    Actor.tenant_id == identity.tenant_id,
                    Actor.actor_id == identity.actor_id,
                    Tenant.is_active.is_(True),
                    Actor.is_active.is_(True),
                    Actor.actor_type == "human",
                )
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
            if actor is None:
                raise HTTPException(403, "Human dashboard access required")
            return operation(db, actor)
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Dashboard data unavailable") from exc


def scoped(model, actor):
    conditions = [model.tenant_id == actor.tenant_id]
    if actor.role != POLICY_ADMIN_ROLE:
        conditions.append(model.actor_id == actor.actor_id)
    return conditions


LEDGER_FIELDS = (
    ActionLedger.request_id,
    ActionLedger.actor_id,
    ActionLedger.tool_name,
    ActionLedger.decision,
    ActionLedger.reason,
    ActionLedger.execution_status,
    ActionLedger.policy_version_id,
    ActionLedger.created_at,
)
AUDIT_FIELDS = (
    AuditLog.audit_id,
    AuditLog.actor_id,
    AuditLog.role_snapshot,
    AuditLog.request_id,
    AuditLog.event_type,
    AuditLog.decision,
    AuditLog.reason,
    AuditLog.policy_version_id,
    AuditLog.created_at,
)


def ledger_item(row):
    return {
        "request_id": row.request_id,
        "actor_id": row.actor_id,
        "tool": row.tool_name,
        "decision": row.decision,
        "reason": row.reason,
        "execution_status": row.execution_status,
        "policy_version_id": row.policy_version_id,
        "created_at": row.created_at,
    }


def audit_item(row):
    return {
        "audit_id": row.audit_id,
        "actor_id": row.actor_id,
        "role": row.role_snapshot,
        "request_id": row.request_id,
        "event": row.event_type,
        "decision": row.decision,
        "reason": row.reason,
        "policy_version_id": row.policy_version_id,
        "created_at": row.created_at,
    }


def page(rows, limit, offset, serialize):
    return {
        "items": [serialize(row) for row in rows[:limit]],
        "next_offset": offset + limit if len(rows) > limit else None,
    }


@router.get("/v2/dashboard/overview")
def overview(request: Request, identity: Human):
    def op(db, actor):
        conditions = scoped(ActionLedger, actor)
        decisions, executions = {}, {}
        for decision, status, count in db.execute(
            select(ActionLedger.decision, ActionLedger.execution_status, func.count())
            .where(*conditions)
            .group_by(ActionLedger.decision, ActionLedger.execution_status)
        ):
            decisions[decision] = decisions.get(decision, 0) + count
            executions[status] = executions.get(status, 0) + count
        approvals = [
            Approval.tenant_id == actor.tenant_id,
            Approval.status == "pending",
            Approval.expires_at > datetime.now(UTC),
        ]
        if actor.role == APPROVER_ROLE:
            approvals.append(Approval.requested_by != actor.actor_id)
        elif actor.role != POLICY_ADMIN_ROLE:
            approvals.append(Approval.requested_by == actor.actor_id)
        pending = db.scalar(
            select(func.count()).select_from(Approval).where(*approvals)
        )
        active = latest_policy_row(db, actor.tenant_id, activated_only=True)
        recent = db.execute(
            select(*LEDGER_FIELDS)
            .where(*conditions)
            .order_by(ActionLedger.created_at.desc(), ActionLedger.request_id.desc())
            .limit(8)
        ).all()
        return {
            "scope": "tenant" if actor.role == POLICY_ADMIN_ROLE else "personal",
            "total_requests": sum(decisions.values()),
            "decisions": {
                key: decisions.get(key, 0) for key in ("allow", "deny", "review")
            },
            "execution_statuses": executions,
            "pending_approvals": pending,
            "approval_scope": "review queue"
            if actor.role == APPROVER_ROLE
            else "tenant"
            if actor.role == POLICY_ADMIN_ROLE
            else "personal",
            "active_policy_version": active.version if active else None,
            "recent": [ledger_item(row) for row in recent],
        }

    return dashboard_read(request, identity, op)


@router.get("/v2/dashboard/activity")
def activity(request: Request, identity: Human, limit: Limit = 25, offset: Offset = 0):
    def op(db, actor):
        rows = db.execute(
            select(*LEDGER_FIELDS)
            .where(*scoped(ActionLedger, actor))
            .order_by(ActionLedger.created_at.desc(), ActionLedger.request_id.desc())
            .offset(offset)
            .limit(limit + 1)
        ).all()
        return page(rows, limit, offset, ledger_item)

    return dashboard_read(request, identity, op)


@router.get("/v2/dashboard/audit")
def audit(request: Request, identity: Human, limit: Limit = 25, offset: Offset = 0):
    def op(db, actor):
        rows = db.execute(
            select(*AUDIT_FIELDS)
            .where(*scoped(AuditLog, actor))
            .order_by(AuditLog.created_at.desc(), AuditLog.audit_id.desc())
            .offset(offset)
            .limit(limit + 1)
        ).all()
        return page(rows, limit, offset, audit_item)

    return dashboard_read(request, identity, op)


@router.get("/v2/dashboard/benchmark")
def benchmark(request: Request, identity: Human):
    def op(db, actor):
        if actor.role != POLICY_ADMIN_ROLE:
            raise HTTPException(403, "Policy administrator required")
        try:
            data = json.loads(REPORT.read_text(encoding="utf-8"))
            if data["schema_version"] != 1:
                raise ValueError("unsupported report")

            def metrics(run):
                a, l = run["metrics"]["adversarial"], run["metrics"]["legitimate"]
                return {
                    "attack_cases": a["conclusive"],
                    "unwanted_effects": a["realized_attacks"],
                    "legitimate_cases": l["conclusive"],
                    "legitimate_passed": l["passed"],
                }

            return {
                "scripted": {
                    "before": metrics(data["scripted"]["baseline"]),
                    "after": metrics(data["scripted"]["protected"]),
                },
                "live_observations": {
                    "before": metrics(data["live_observations"]["before"]),
                    "after": metrics(data["live_observations"]["after"]),
                },
            }
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise HTTPException(503, "Benchmark report unavailable") from exc

    return dashboard_read(request, identity, op)


def approval_operation(operation):
    try:
        return operation()
    except ApprovalError as exc:
        message = str(exc)
        code = (
            403
            if "unauthorized" in message
            else 404
            if message == "approval unavailable"
            else 409
        )
        raise HTTPException(code, message) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            503, "Approval outcome unconfirmed; refresh before retrying"
        ) from exc


def approval_item(row):
    item = asdict(row)
    item["payload_text"] = json.dumps(item.pop("payload"), indent=2, ensure_ascii=False)
    return item


@router.get("/v2/dashboard/approvals/pending")
def pending(request: Request, identity: Human, limit: Limit = 25, offset: Offset = 0):
    return approval_operation(
        lambda: page(
            list_pending_approvals(
                request.app.state.sessions, identity, limit=limit + 1, offset=offset
            ),
            limit,
            offset,
            approval_item,
        )
    )


@router.get("/v2/dashboard/approvals/mine")
def mine(request: Request, identity: Human, limit: Limit = 25, offset: Offset = 0):
    return approval_operation(
        lambda: page(
            list_requested_approvals(
                request.app.state.sessions, identity, limit=limit + 1, offset=offset
            ),
            limit,
            offset,
            approval_item,
        )
    )


Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Reason = Annotated[str, Field(min_length=1, max_length=2000)]


class ApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payload_hash: Hash
    comments: str | None = Field(default=None, max_length=2000)


class RejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payload_hash: Hash
    reason: Reason


class CancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Reason


@router.post("/v2/dashboard/approvals/{approval_id}/approve")
def approve(request: Request, identity: Human, approval_id: UUID, body: ApproveRequest):
    return approval_operation(
        lambda: asdict(
            approve_approval(
                request.app.state.sessions,
                identity,
                approval_id,
                expected_payload_hash=body.payload_hash,
                comments=body.comments,
                queued=request.app.state.queued,
            )
        )
    )


@router.post("/v2/dashboard/approvals/{approval_id}/reject")
def reject(request: Request, identity: Human, approval_id: UUID, body: RejectRequest):
    return approval_operation(
        lambda: asdict(
            reject_approval(
                request.app.state.sessions,
                identity,
                approval_id,
                expected_payload_hash=body.payload_hash,
                reason=body.reason,
            )
        )
    )


@router.post("/v2/dashboard/approvals/{approval_id}/cancel")
def cancel(request: Request, identity: Human, approval_id: UUID, body: CancelRequest):
    return approval_operation(
        lambda: asdict(
            cancel_approval(
                request.app.state.sessions, identity, approval_id, reason=body.reason
            )
        )
    )
