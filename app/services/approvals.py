"""Trusted-host approval queue, authorization, expiry and local execution."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select

from app.models import (
    ActionLedger,
    Actor,
    Approval,
    AuditLog,
    ExecutionJob,
    Refund,
    Tenant,
)
from app.schemas.actions import Action
from app.services.handlers import LOCAL_HANDLERS
from app.services.policies import PolicyResolutionError, get_active_policy
from app.services.policy_engine import APPROVER_ROLE, ActorContext
from app.services.postgres import Identity, decide, payload_digest, replay_result


class ApprovalError(ValueError):
    """Approval operation cannot safely proceed."""


@dataclass(frozen=True)
class PendingApproval:
    approval_id: UUID
    request_id: str
    requested_by: UUID
    payload: dict
    payload_hash: str
    policy_version_id: UUID | None
    expires_at: datetime


@dataclass(frozen=True)
class ApprovalOutcome:
    status: str
    execution_status: str
    reason: str
    replayed: bool = False


@dataclass(frozen=True)
class RequestApproval:
    approval_id: UUID
    request_id: str
    payload: dict
    status: str
    execution_status: str
    expires_at: datetime
    reviewed_by: UUID | None
    cancelled_by: UUID | None
    comments: str | None


def _utc(value: datetime) -> datetime:
    # PostgreSQL returns timezone-aware timestamps; SQLite tests do not.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _require_active_actor(db, identity: Identity, error: str) -> Actor:
    account = db.execute(
        select(Actor, Tenant.is_active)
        .join(Tenant)
        .where(
            Actor.tenant_id == identity.tenant_id,
            Actor.actor_id == identity.actor_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if account is None:
        raise ApprovalError(error)
    actor, tenant_active = account
    if not (tenant_active and actor.is_active):
        raise ApprovalError(error)
    return actor


def require_reviewer(db, identity: Identity) -> Actor:
    actor = _require_active_actor(db, identity, "review unauthorized")
    if actor.actor_type != "human" or actor.role != APPROVER_ROLE:
        raise ApprovalError("review unauthorized")
    return actor


def list_pending_approvals(
    sessions, identity: Identity, *, limit=None, offset=0
) -> list[PendingApproval]:
    """Unexpired, unexecuted requests owned by the reviewer's tenant."""
    with sessions.begin() as db:
        reviewer = require_reviewer(db, identity)
        rows = db.execute(
            select(Approval, ActionLedger)
            .join(ActionLedger, Approval.request_id == ActionLedger.request_id)
            .where(
                Approval.tenant_id == reviewer.tenant_id,
                ActionLedger.tenant_id == reviewer.tenant_id,
                Approval.requested_by == ActionLedger.actor_id,
                Approval.requested_by != reviewer.actor_id,
                Approval.status == "pending",
                Approval.expires_at > datetime.now(UTC),
                ActionLedger.decision == "review",
                ActionLedger.execution_status == "pending",
                ~select(Refund.refund_id)
                .where(
                    Refund.tenant_id == Approval.tenant_id,
                    Refund.request_id == Approval.request_id,
                )
                .exists(),
            )
            .order_by(Approval.created_at, Approval.approval_id)
            .offset(offset)
            .limit(limit)
        ).all()
        return [
            PendingApproval(
                row.approval_id,
                row.request_id,
                row.requested_by,
                ledger.payload,
                ledger.payload_hash,
                ledger.policy_version_id,
                _utc(row.expires_at),
            )
            for row, ledger in rows
        ]


def list_requested_approvals(
    sessions, identity: Identity, *, limit=None, offset=0
) -> list[RequestApproval]:
    """An active requester may see only their own approval history."""
    with sessions.begin() as db:
        actor = _require_active_actor(db, identity, "request access unauthorized")
        rows = db.execute(
            select(Approval, ActionLedger)
            .join(ActionLedger, Approval.request_id == ActionLedger.request_id)
            .where(
                Approval.tenant_id == actor.tenant_id,
                ActionLedger.tenant_id == actor.tenant_id,
                Approval.requested_by == actor.actor_id,
                ActionLedger.actor_id == actor.actor_id,
            )
            .order_by(Approval.created_at, Approval.approval_id)
            .offset(offset)
            .limit(limit)
        ).all()
        return [
            RequestApproval(
                row.approval_id,
                row.request_id,
                ledger.payload,
                row.status,
                ledger.execution_status,
                _utc(row.expires_at),
                row.reviewed_by,
                row.cancelled_by,
                row.comments,
            )
            for row, ledger in rows
        ]


def _lock_approval(db, actor: Actor, approval_id: UUID, *, own: bool):
    """Lock scoped approval and ledger; authorize ownership before reading data."""
    if not isinstance(approval_id, UUID):
        raise ApprovalError("approval unavailable")
    owner = (
        Approval.requested_by == actor.actor_id
        if own
        else Approval.requested_by != actor.actor_id
    )
    approval = db.scalar(
        select(Approval)
        .where(
            Approval.tenant_id == actor.tenant_id,
            Approval.approval_id == approval_id,
            owner,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if approval is None:
        raise ApprovalError("approval unavailable")
    ledger = db.get(
        ActionLedger,
        (actor.tenant_id, approval.request_id),
        with_for_update=True,
        populate_existing=True,
    )
    if (
        ledger is None
        or ledger.actor_id != approval.requested_by
        or ledger.decision != "review"
        or (approval.status == "pending" and ledger.execution_status != "pending")
    ):
        raise ApprovalError("invalid approval state")
    existing = db.scalar(
        select(Refund).where(
            Refund.tenant_id == actor.tenant_id,
            Refund.request_id == ledger.request_id,
        )
    )
    job = db.get(
        ExecutionJob, (actor.tenant_id, ledger.request_id), populate_existing=True
    )
    if ledger.tool_name in LOCAL_HANDLERS:
        handler = LOCAL_HANDLERS[ledger.tool_name]
        action = _original_action(ledger, ledger.payload_hash)
        snapshot = handler.load_prior(db, actor.tenant_id, ledger.request_id)
        if (
            existing is not None
            or job is not None
            or handler.replay(snapshot, action) is None
        ):
            raise ApprovalError("invalid approval state")
        return approval, ledger, None
    if approval.status == "approved":
        action = _original_action(ledger, ledger.payload_hash)
        if replay_result(ledger, approval, existing, action, job) is None:
            raise ApprovalError("invalid approval state")
        return approval, ledger, existing
    if job is not None:
        raise ApprovalError("invalid approval state")
    expected_status = {
        "pending": "pending",
        "approved": "succeeded",
        "rejected": "not_executed",
        "expired": "not_executed",
        "cancelled": "not_executed",
    }.get(approval.status)
    if (
        expected_status is None
        or ledger.execution_status != expected_status
        or ((existing is not None) != (approval.status == "approved"))
    ):
        raise ApprovalError("invalid approval state")
    if approval.status == "cancelled" and approval.cancelled_by != ledger.actor_id:
        raise ApprovalError("invalid approval state")
    return approval, ledger, existing


def lock_review(db, identity: Identity, approval_id: UUID):
    reviewer = require_reviewer(db, identity)
    approval, ledger, existing = _lock_approval(db, reviewer, approval_id, own=False)
    return reviewer, approval, ledger, existing


def expire_approval(sessions, identity: Identity, approval_id: UUID) -> str:
    """Persist expiry exactly once; no reviewer decision or refund is created."""
    with sessions.begin() as db:
        reviewer, approval, ledger, _ = lock_review(db, identity, approval_id)
        if approval.status != "pending":
            return approval.status
        # Check the deadline after acquiring locks, not when the caller arrived.
        if datetime.now(UTC) < _utc(approval.expires_at):
            raise ApprovalError("approval has not expired")
        _expire_locked(db, reviewer, approval, ledger)
        return approval.status


def _expire_locked(db, actor, approval, ledger):
    approval.status = "expired"
    ledger.execution_status = "not_executed"
    db.add(
        AuditLog(
            tenant_id=actor.tenant_id,
            actor_id=actor.actor_id,
            role_snapshot=actor.role,
            request_id=ledger.request_id,
            policy_version_id=ledger.policy_version_id,
            event_type="approval_expired",
            decision="expired",
            reason="approval deadline elapsed",
            event_metadata={
                "approval_id": str(approval.approval_id),
                "previous_status": "pending",
                "status": "expired",
                "requested_by": str(approval.requested_by),
                "payload_hash": ledger.payload_hash,
            },
        )
    )


def _original_action(ledger, expected_payload_hash):
    if expected_payload_hash != ledger.payload_hash:
        raise ApprovalError("approval payload changed")
    try:
        handler = LOCAL_HANDLERS.get(ledger.tool_name)
        action = (handler.command_type if handler else Action).model_validate(
            ledger.payload
        )
    except ValidationError as exc:
        raise ApprovalError("invalid original action") from exc
    if (
        action.tool not in ("refund", *LOCAL_HANDLERS)
        or action.tool != ledger.tool_name
        or payload_digest(action.model_dump()) != ledger.payload_hash
    ):
        raise ApprovalError("invalid original action")
    return action


def _reason(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 2000
        or "\x00" in value
    ):
        raise ApprovalError("invalid decision reason")
    return value.strip()


def _close_pending(db, actor, approval, ledger, *, status, reason):
    """Caller holds the approval and ledger locks and has authorized the actor."""
    if approval.status != "pending":
        return ApprovalOutcome(
            approval.status,
            ledger.execution_status,
            f"approval already {approval.status}",
            True,
        )
    now = datetime.now(UTC)
    if now >= _utc(approval.expires_at):
        _expire_locked(db, actor, approval, ledger)
        return ApprovalOutcome("expired", "not_executed", "approval deadline elapsed")
    approval.status = status
    approval.comments = reason
    ledger.execution_status = "not_executed"
    if status == "rejected":
        approval.reviewed_by = actor.actor_id
        approval.reviewed_at = now
    elif status == "cancelled":
        approval.cancelled_by = actor.actor_id
        approval.cancelled_at = now
    else:
        raise ApprovalError("invalid terminal transition")
    db.add(
        AuditLog(
            tenant_id=actor.tenant_id,
            actor_id=actor.actor_id,
            role_snapshot=actor.role,
            request_id=ledger.request_id,
            policy_version_id=ledger.policy_version_id,
            event_type=f"approval_{status}",
            decision=status,
            reason=reason,
            event_metadata={
                "approval_id": str(approval.approval_id),
                "previous_status": "pending",
                "status": status,
                "requested_by": str(approval.requested_by),
                "payload_hash": ledger.payload_hash,
            },
        )
    )
    return ApprovalOutcome(status, "not_executed", f"approval {status}")


def reject_approval(
    sessions,
    identity: Identity,
    approval_id: UUID,
    *,
    expected_payload_hash: str,
    reason: str,
) -> ApprovalOutcome:
    with sessions.begin() as db:
        return reject(
            db,
            identity,
            approval_id,
            expected_payload_hash=expected_payload_hash,
            reason=reason,
        )


def reject(
    db,
    identity: Identity,
    approval_id: UUID,
    *,
    expected_payload_hash: str,
    reason: str,
) -> ApprovalOutcome:
    """An independent active human reviewer can block the original request."""
    reason = _reason(reason)
    reviewer, approval, ledger, _ = lock_review(db, identity, approval_id)
    if (
        not isinstance(expected_payload_hash, str)
        or expected_payload_hash != ledger.payload_hash
    ):
        raise ApprovalError("approval payload changed")
    return _close_pending(
        db, reviewer, approval, ledger, status="rejected", reason=reason
    )


def cancel_approval(
    sessions, identity: Identity, approval_id: UUID, *, reason: str
) -> ApprovalOutcome:
    with sessions.begin() as db:
        return cancel(db, identity, approval_id, reason=reason)


def cancel(
    db, identity: Identity, approval_id: UUID, *, reason: str
) -> ApprovalOutcome:
    """Only the original active requester may withdraw an unexecuted request."""
    reason = _reason(reason)
    requester = _require_active_actor(db, identity, "cancellation unauthorized")
    approval, ledger, _ = _lock_approval(db, requester, approval_id, own=True)
    return _close_pending(
        db, requester, approval, ledger, status="cancelled", reason=reason
    )


def approve_approval(
    sessions,
    identity: Identity,
    approval_id: UUID,
    *,
    expected_payload_hash: str,
    comments: str | None = None,
    queued=False,
) -> ApprovalOutcome:
    """Atomically approve and simulate the original refund, or leave it unexecuted."""
    with sessions.begin() as db:
        return approve(
            db,
            identity,
            approval_id,
            expected_payload_hash=expected_payload_hash,
            comments=comments,
            queued=queued,
        )


def approve(
    db,
    identity: Identity,
    approval_id: UUID,
    *,
    expected_payload_hash: str,
    comments: str | None = None,
    queued=False,
) -> ApprovalOutcome:
    """Review and execute inside the caller's transaction; no external provider."""
    if not isinstance(expected_payload_hash, str):
        raise ApprovalError("invalid approval payload hash")
    if comments is not None and (
        not isinstance(comments, str) or len(comments) > 2000 or "\x00" in comments
    ):
        raise ApprovalError("invalid review comments")
    reviewer, approval, ledger, _ = lock_review(db, identity, approval_id)

    def outcome(reason, replayed=False):
        return ApprovalOutcome(
            approval.status, ledger.execution_status, reason, replayed
        )

    def expired():
        if datetime.now(UTC) >= _utc(approval.expires_at):
            _expire_locked(db, reviewer, approval, ledger)
            return True
        return False

    if approval.status == "pending" and expired():
        return outcome("approval deadline elapsed")
    action = _original_action(ledger, expected_payload_hash)
    handler = LOCAL_HANDLERS.get(action.tool)
    if approval.status == "approved":
        reason = (
            "tool already executed"
            if handler
            else (
                "refund already executed"
                if ledger.execution_status == "succeeded"
                else "refund already approved"
            )
        )
        return outcome(reason, replayed=True)
    if approval.status != "pending":
        return outcome(f"approval already {approval.status}", replayed=True)

    # The shared reviewer/tenant locks also serialize policy publication.
    # Lock the requester so deactivation and role changes cannot race execution.
    requester = db.get(
        Actor,
        (reviewer.tenant_id, ledger.actor_id),
        with_for_update={"read": True},
        populate_existing=True,
    )
    policy_id = None
    metadata = {
        "approval_id": str(approval.approval_id),
        "requested_by": str(ledger.actor_id),
        "original_policy_version_id": str(ledger.policy_version_id)
        if ledger.policy_version_id
        else None,
        "payload_hash": ledger.payload_hash,
        "previous_status": "pending",
    }

    def audit(event, decision, reason):
        db.add(
            AuditLog(
                tenant_id=reviewer.tenant_id,
                actor_id=reviewer.actor_id,
                role_snapshot=reviewer.role,
                request_id=ledger.request_id,
                policy_version_id=policy_id,
                event_type=event,
                decision=decision,
                reason=reason,
                event_metadata={**metadata, "status": approval.status},
            )
        )

    try:
        active = get_active_policy(db, reviewer.tenant_id)
    except PolicyResolutionError as exc:
        policy_id = exc.policy_version_id
        reason = "invalid policy" if policy_id else "policy unavailable"
    else:
        policy_id = active.policy_version_id
        metadata["authorization_policy_version"] = active.config.version
        if requester is None or not requester.is_active:
            reason = "identity unavailable"
        else:
            # The original gateway's order lock and fresh cumulative sum are
            # reused. Approval overrides only the automatic limit, never deny.
            result = (handler.decide if handler else decide)(
                db,
                ActorContext(
                    reviewer.tenant_id,
                    requester.role,
                    requester.is_active,
                    True,
                    requester.actor_id,
                ),
                action,
                active,
            )
            reason = None if result.decision in ("allow", "review") else result.reason
            if reason is None and handler is not None:
                review_check = getattr(handler, "review_denial", None)
                if review_check:
                    reason = review_check(db, reviewer, action)

    # The order lock may have waited past the deadline; check again immediately
    # before changing review state, using the same timestamp for reviewed_at.
    now = datetime.now(UTC)
    if now >= _utc(approval.expires_at):
        _expire_locked(db, reviewer, approval, ledger)
        return outcome("approval deadline elapsed")
    if reason is not None:
        audit("approval_blocked", "deny", reason)
        return outcome(reason)

    approval.status = "approved"
    approval.reviewed_by = reviewer.actor_id
    approval.reviewed_at = now
    approval.comments = comments
    ledger.execution_status = "pending" if queued and handler is None else "succeeded"
    metadata["requester_role"] = requester.role
    if comments is not None:
        metadata["comments"] = comments
    if handler is not None:
        handler.apply_allowed(
            db,
            {"tenant_id": reviewer.tenant_id, "request_id": ledger.request_id},
            action,
            False,
        )
        audit("approval_executed", "allow", "human-approved local tool executed")
        return outcome("tool executed")
    db.add(
        (ExecutionJob if queued else Refund)(
            tenant_id=reviewer.tenant_id,
            request_id=ledger.request_id,
            order_id=action.order,
            amount=action.amount,
        )
    )
    audit(
        "approval_queued" if queued else "approval_executed",
        "allow",
        "human-approved refund queued" if queued else "human-approved refund executed",
    )
    return outcome("refund queued" if queued else "refund executed")
