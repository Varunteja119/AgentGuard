"""Transactional refund gateway for trusted host identities."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import and_, func, select, text

from app.models import (
    ActionLedger,
    Actor,
    Approval,
    AuditLog,
    ExecutionJob,
    Order,
    Refund,
    Tenant,
)
from app.schemas.actions import (
    REQUEST_ID_PATTERN,
    Action,
    Result,
    ToolCommand,
    ToolResult,
)
from app.services.policies import PolicyResolutionError, get_active_policy
from app.services.policy_engine import (
    ActorContext,
    OrderSnapshot,
    evaluate_refund,
    role_allowed,
)


@dataclass(frozen=True)
class Identity:
    tenant_id: UUID
    actor_id: UUID


DEMO = Identity(UUID(int=101), UUID(int=102))
APPROVAL_WINDOW = timedelta(hours=24)


def payload_digest(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


RESERVED_STATUSES = ("pending", "executing", "uncertain")


@dataclass(frozen=True)
class PriorSnapshot:
    ledger: ActionLedger | None
    details: tuple = ()


class GatewayHandler(Protocol):
    """Tool-specific hooks; the gateway owns transactions, ledger and audit."""

    command_type: type[ToolCommand]

    def load_prior(self, db, tenant, request_id) -> PriorSnapshot: ...
    def role_allowed(self, role, config) -> bool: ...
    def replay(self, snapshot: PriorSnapshot, action: ToolCommand) -> Result | None: ...
    def metadata(self, config) -> dict: ...
    def decide(self, db, actor, action: ToolCommand, active) -> Result: ...
    def allowed_status(self, queued: bool) -> str: ...
    def apply_allowed(self, db, key: dict, action: ToolCommand, queued: bool): ...


class RefundGatewayHandler:
    command_type = Action

    def load_prior(self, db, tenant, request_id):
        # One committed snapshot is required for refund/provider/approval replay.
        row = db.execute(
            select(ActionLedger, Approval, Refund, ExecutionJob)
            .outerjoin(
                Approval,
                and_(
                    Approval.tenant_id == ActionLedger.tenant_id,
                    Approval.request_id == ActionLedger.request_id,
                ),
            )
            .outerjoin(
                Refund,
                and_(
                    Refund.tenant_id == ActionLedger.tenant_id,
                    Refund.request_id == ActionLedger.request_id,
                ),
            )
            .outerjoin(
                ExecutionJob,
                and_(
                    ExecutionJob.tenant_id == ActionLedger.tenant_id,
                    ExecutionJob.request_id == ActionLedger.request_id,
                ),
            )
            .where(
                ActionLedger.tenant_id == tenant, ActionLedger.request_id == request_id
            )
            .execution_options(populate_existing=True)
        ).one_or_none()
        return PriorSnapshot(row[0], tuple(row[1:])) if row else PriorSnapshot(None)

    def role_allowed(self, role, config):
        return role_allowed(role, config)

    def replay(self, snapshot, action):
        approval, refund, job = snapshot.details
        return replay_result(snapshot.ledger, approval, refund, action, job)

    def metadata(self, config):
        return {"auto_limit_fils": config.refund.automatic_cumulative_limit}

    def decide(self, db, actor, action, active):
        return decide(db, actor, action, active)

    def allowed_status(self, queued):
        return "pending" if queued else "succeeded"

    def apply_allowed(self, db, key, action, queued):
        if queued:
            db.add(ExecutionJob(**key, order_id=action.order, amount=action.amount))
        else:
            db.add(Refund(**key, order_id=action.order, amount=action.amount))


REFUND_HANDLER = RefundGatewayHandler()


def replay_result(prior, approval, refund, action, job=None):
    """Validate one committed snapshot before reporting a historical outcome."""
    matches_refund = refund is not None and (
        refund.order_id == action.order and refund.amount == action.amount
    )
    if job is not None:
        if (
            job.order_id != action.order
            or job.amount != action.amount
            or job.status != prior.execution_status
            or job.status not in (*RESERVED_STATUSES, "succeeded", "failed")
            or not 0 <= job.attempt_count <= 3
            or (
                job.status == "pending"
                and (job.attempt_count != 0 or job.provider_id is not None)
            )
            or (
                job.status in ("executing", "uncertain", "succeeded")
                and job.attempt_count < 1
            )
            or (job.provider_id is not None and job.attempt_count < 1)
            or (
                job.status == "failed"
                and job.provider_id is not None
                and job.provider_reference is None
            )
            or (job.status == "succeeded" and not matches_refund)
            or (job.status != "succeeded" and refund is not None)
            or not (
                (prior.decision == "allow" and approval is None)
                or (
                    prior.decision == "review"
                    and approval is not None
                    and approval.status == "approved"
                    and approval.requested_by == prior.actor_id
                )
            )
        ):
            return None
    elif prior.decision == "review":
        if approval is None or approval.requested_by != prior.actor_id:
            return None
        expected = {
            "pending": "pending",
            "approved": "succeeded",
            "rejected": "not_executed",
            "expired": "not_executed",
            "cancelled": "not_executed",
        }.get(approval.status)
        if expected is None or prior.execution_status != expected:
            return None
        if (
            (approval.status == "approved" and not matches_refund)
            or (approval.status != "approved" and refund is not None)
            or (
                approval.status == "cancelled"
                and approval.cancelled_by != prior.actor_id
            )
        ):
            return None
    elif prior.decision == "allow":
        if (
            prior.execution_status != "succeeded"
            or approval is not None
            or not matches_refund
        ):
            return None
    elif prior.decision == "deny":
        if (
            prior.execution_status != "not_executed"
            or approval is not None
            or refund is not None
        ):
            return None
    else:
        return None
    return Result(
        decision="replay",
        reason=f"{prior.decision} {prior.reason}",
        execution_status=prior.execution_status,
        approval_status=approval.status if approval is not None else None,
        approval_id=approval.approval_id if approval is not None else None,
    )


def submit_action(
    sessions, identity: Identity, request_id: str, action: Action, *, queued=False
) -> Result:
    with sessions.begin() as db:
        return evaluate(db, identity, request_id, action, queued=queued)


def evaluate(db, identity, request_id, action, *, queued=False):
    return evaluate_command(
        db, identity, request_id, action, REFUND_HANDLER, queued=queued
    )


def evaluate_command(
    db, identity, request_id, action, handler: GatewayHandler, *, queued=False
):
    # Direct SDK callers do not pass through FastAPI validation. Snapshot the
    # validated action before hashing, authorizing or creating any ledger row.
    if not isinstance(request_id, str) or not re.fullmatch(
        REQUEST_ID_PATTERN, request_id
    ):
        return Result(decision="deny", reason="invalid request ID")
    if not isinstance(action, handler.command_type):
        return Result(decision="deny", reason="invalid action")
    try:
        action = handler.command_type.model_validate(action.model_dump(warnings=False))
    except ValidationError:
        return Result(decision="deny", reason="invalid action")

    tenant, actor_id = identity.tenant_id, identity.actor_id
    # Shared locks keep the role and account status stable until commit.
    account = db.execute(
        select(Actor, Tenant.is_active)
        .join(Tenant)
        .where(
            Actor.tenant_id == tenant,
            Actor.actor_id == actor_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if account is None:
        return Result(decision="deny", reason="identity unavailable")

    actor, tenant_active = account
    if not tenant_active or not actor.is_active:
        db.add(
            AuditLog(
                tenant_id=tenant,
                actor_id=actor_id,
                role_snapshot=actor.role,
                event_type="unauthorized",
                decision="deny",
                reason="identity unavailable",
                event_metadata={"request_id": request_id},
            )
        )
        return Result(decision="deny", reason="identity unavailable")

    key = {"tenant_id": tenant, "request_id": request_id}
    payload = action.model_dump()
    digest = payload_digest(payload)

    # A missing ledger row cannot be locked with FOR UPDATE. Serialize first use
    # even when concurrent submissions name different orders.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"{tenant}:{request_id}"},
        )

    snapshot = handler.load_prior(db, tenant, request_id)
    prior = snapshot.ledger
    metadata = {"payload_hash": digest}
    try:
        active = get_active_policy(db, tenant)
    except PolicyResolutionError as exc:
        policy_version_id = exc.policy_version_id
        result = Result(
            decision="deny",
            reason="invalid policy" if policy_version_id else "policy unavailable",
        )
        event = "policy_unavailable"
    else:
        policy_version_id = active.policy_version_id
        metadata["authorization_policy_version_id"] = str(active.policy_version_id)
        metadata["authorization_policy_version"] = active.config.version
        if not handler.role_allowed(actor.role, active.config):
            result = Result(decision="deny", reason="role")
            event = "unauthorized"
        elif prior is not None:
            if (
                prior.actor_id != actor_id
                or prior.payload != payload
                or prior.payload_hash != digest
                or prior.tool_name != action.tool
            ):
                result = Result(decision="deny", reason="request ID conflict")
                event = "conflict"
            else:
                result = handler.replay(snapshot, action)
                if result is None:
                    result = Result(decision="deny", reason="invalid action state")
                    event = "state_conflict"
                else:
                    recheck = getattr(handler, "replay_denial", None)
                    denial = (
                        recheck(
                            db,
                            ActorContext(
                                tenant,
                                actor.role,
                                actor.is_active,
                                tenant_active,
                                actor_id,
                            ),
                            active,
                            action,
                            snapshot,
                            result,
                        )
                        if recheck
                        else None
                    )
                    if denial:
                        result = Result(
                            decision="deny",
                            reason=denial,
                            execution_status="not_executed",
                        )
                        event = "replay_blocked"
                    else:
                        event = "retry"
                        # Preserve the original decision's policy, including legacy NULL.
                        policy_version_id = prior.policy_version_id
        else:
            metadata.update(handler.metadata(active.config))
            result = handler.decide(
                db,
                ActorContext(
                    tenant, actor.role, actor.is_active, tenant_active, actor_id
                ),
                action,
                active,
            )
            event = "action"

    if prior is None:
        status = {
            "allow": handler.allowed_status(queued),
            "review": "pending",
            "deny": "not_executed",
        }
        result.execution_status = status[result.decision]
        db.add(
            ActionLedger(
                **key,
                actor_id=actor_id,
                tool_name=action.tool,
                payload=payload,
                payload_hash=digest,
                decision=result.decision,
                reason=result.reason,
                execution_status=status[result.decision],
                policy_version_id=policy_version_id,
            )
        )
        db.flush()
        if result.decision == "allow":
            data = handler.apply_allowed(db, key, action, queued)
            if data is not None:
                result = ToolResult(**result.model_dump(), data=data)
        elif result.decision == "review":
            now = datetime.now(UTC)
            result.approval_id = uuid4()
            result.approval_status = "pending"
            db.add(
                Approval(
                    **key,
                    approval_id=result.approval_id,
                    requested_by=actor_id,
                    created_at=now,
                    expires_at=now + APPROVAL_WINDOW,
                )
            )

    if result.execution_status is not None:
        metadata["execution_status"] = result.execution_status
    if result.approval_id is not None:
        metadata["approval_id"] = str(result.approval_id)
        metadata["approval_status"] = result.approval_status

    db.add(
        AuditLog(
            **key,
            actor_id=actor_id,
            role_snapshot=actor.role,
            event_type=event,
            decision=result.decision,
            reason=result.reason,
            policy_version_id=policy_version_id,
            event_metadata=metadata,
        )
    )
    return result


def decide(db, actor, action, active, *, exclude_request_id=None):
    snapshot = None
    if action.tool == "refund":
        order = db.get(
            Order,
            (actor.tenant_id, action.order),
            with_for_update=True,
            populate_existing=True,
        )
        if order is not None:
            # A separate statement after locking the order sees the previous
            # writer's commit under PostgreSQL READ COMMITTED isolation.
            total = db.scalar(
                select(func.coalesce(func.sum(Refund.amount), 0)).where(
                    Refund.tenant_id == actor.tenant_id, Refund.order_id == action.order
                )
            )
            reserve_query = select(
                func.coalesce(func.sum(ExecutionJob.amount), 0)
            ).where(
                ExecutionJob.tenant_id == actor.tenant_id,
                ExecutionJob.order_id == action.order,
                ExecutionJob.status.in_(RESERVED_STATUSES),
            )
            if exclude_request_id is not None:
                reserve_query = reserve_query.where(
                    ExecutionJob.request_id != exclude_request_id
                )
            total += db.scalar(reserve_query)
            # PostgreSQL SUM(bigint) returns an exact integral NUMERIC value.
            snapshot = OrderSnapshot(
                order.tenant_id,
                order.order_id,
                order.currency,
                order.paid_amount,
                int(total),
            )
    return evaluate_refund(actor=actor, action=action, order=snapshot, policy=active)
