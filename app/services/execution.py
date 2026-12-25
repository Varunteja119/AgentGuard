"""Trusted worker: claim durably, call provider outside SQL, record outcome."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.orm import aliased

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
from app.schemas.actions import Action
from app.services.payment_provider import PaymentProvider, RefundReceipt, RefundRequest
from app.services.policies import PolicyResolutionError, get_active_policy
from app.services.policy_engine import ActorContext
from app.services.postgres import decide, payload_digest, replay_result

STALE_CLAIM = timedelta(minutes=10)
MAX_ATTEMPTS = 3


class ExecutionError(ValueError):
    """Inconsistent durable state: do not call the provider."""


@dataclass(frozen=True)
class ExecutionOutcome:
    tenant_id: UUID
    request_id: str
    status: str


@dataclass(frozen=True)
class Claim:
    request: RefundRequest
    token: UUID
    actor_role: str
    policy_id: UUID | None
    provider_id: UUID
    source: str = "execution_worker"


def _snapshot(db, job):
    key = (job.tenant_id, job.request_id)
    ledger = db.get(ActionLedger, key, with_for_update=True, populate_existing=True)
    if ledger is None:
        raise ExecutionError("missing execution ledger")
    try:
        action = Action.model_validate(ledger.payload)
    except ValidationError as exc:
        raise ExecutionError("invalid execution payload") from exc
    approval = db.scalar(
        select(Approval).where(
            Approval.tenant_id == job.tenant_id, Approval.request_id == job.request_id
        )
    )
    refund = db.scalar(
        select(Refund).where(
            Refund.tenant_id == job.tenant_id, Refund.request_id == job.request_id
        )
    )
    if (
        ledger.tool_name != "refund"
        or action.tool != "refund"
        or payload_digest(action.model_dump()) != ledger.payload_hash
        or replay_result(ledger, approval, refund, action, job) is None
    ):
        raise ExecutionError("invalid execution state")
    return ledger, action


def _audit(db, ledger, job, role, policy_id, reason, *, source="execution_worker"):
    db.add(
        AuditLog(
            tenant_id=job.tenant_id,
            request_id=job.request_id,
            actor_id=ledger.actor_id,
            role_snapshot=role,
            policy_version_id=policy_id,
            event_type=f"{'execution' if source == 'execution_worker' else 'reconciliation'}_{job.status}",
            decision=job.status,
            reason=reason,
            event_metadata={
                "source": source,
                "claim_token": str(job.claim_token),
                "provider_id": str(job.provider_id) if job.provider_id else None,
                "attempt_count": job.attempt_count,
                "payload_hash": ledger.payload_hash,
                "provider_reference": str(job.provider_reference)
                if job.provider_reference
                else None,
            },
        )
    )


def _outcome(job):
    return ExecutionOutcome(job.tenant_id, job.request_id, job.status)


def _actor(db, job):
    original = db.get(ActionLedger, (job.tenant_id, job.request_id))
    if original is None:
        raise ExecutionError("missing execution ledger")
    return db.execute(
        select(Actor, Tenant.is_active)
        .join(Tenant)
        .where(Actor.tenant_id == job.tenant_id, Actor.actor_id == original.actor_id)
        .with_for_update(read=True)
    ).one()


def _authorize(db, job, ledger, action, actor, tenant_active):
    if ledger.actor_id != actor.actor_id:
        raise ExecutionError("execution actor changed")
    try:
        active = get_active_policy(db, job.tenant_id)
    except PolicyResolutionError as exc:
        return exc.policy_version_id, "policy unavailable at execution"
    result = decide(
        db,
        ActorContext(job.tenant_id, actor.role, actor.is_active, tenant_active),
        action,
        active,
        exclude_request_id=job.request_id,
    )
    if result.decision == "deny" or (
        result.decision == "review"
        and ledger.decision == "allow"
        and active.policy_version_id != ledger.policy_version_id
    ):
        return (
            active.policy_version_id,
            f"execution authorization blocked: {result.reason}",
        )
    return active.policy_version_id, None


def _other_executing(db, job):
    return (
        db.scalar(
            select(ExecutionJob.request_id)
            .where(
                ExecutionJob.tenant_id == job.tenant_id,
                ExecutionJob.order_id == job.order_id,
                ExecutionJob.request_id != job.request_id,
                ExecutionJob.status == "executing",
            )
            .limit(1)
        )
        is not None
    )


def _provider_id(provider):
    identity = getattr(provider, "provider_id", None)
    if not isinstance(identity, UUID):
        raise ExecutionError("provider identity unavailable")
    return identity


def claim_next(sessions, *, provider_id: UUID) -> Claim | ExecutionOutcome | None:
    """Commit the claim before any external effect; never reclaim executing work."""
    if not isinstance(provider_id, UUID):
        raise ExecutionError("provider identity unavailable")
    with sessions.begin() as db:
        running = aliased(ExecutionJob)
        job = db.scalar(
            select(ExecutionJob)
            .where(
                ExecutionJob.status == "pending",
                ~select(running.request_id)
                .where(
                    running.tenant_id == ExecutionJob.tenant_id,
                    running.order_id == ExecutionJob.order_id,
                    running.status == "executing",
                )
                .exists(),
            )
            .order_by(
                ExecutionJob.created_at, ExecutionJob.tenant_id, ExecutionJob.request_id
            )
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        if job.attempt_count != 0 or job.provider_id is not None:
            raise ExecutionError("invalid pending execution state")
        actor, tenant_active = _actor(db, job)
        ledger, action = _snapshot(db, job)
        request = RefundRequest(
            job.tenant_id, job.request_id, action.order, action.amount
        )
        policy_id, reason = _authorize(db, job, ledger, action, actor, tenant_active)
        if reason is not None:
            # Release a reservation under the same order lock used by submissions.
            db.get(Order, (job.tenant_id, job.order_id), with_for_update=True)
            job.claim_token = uuid4()
            job.claimed_at = datetime.now(UTC)
            job.status = ledger.execution_status = "failed"
            _audit(db, ledger, job, actor.role, policy_id, reason)
            return _outcome(job)
        # decide() acquired the order lock. Recheck after any wait to prevent
        # two workers from executing different refunds on the same order.
        if _other_executing(db, job):
            return None
        job.claim_token = uuid4()
        job.claimed_at = datetime.now(UTC)
        job.provider_id = provider_id
        job.attempt_count += 1
        job.status = ledger.execution_status = "executing"
        _audit(db, ledger, job, actor.role, policy_id, "provider execution claimed")
        return Claim(request, job.claim_token, actor.role, policy_id, provider_id)


def _finish(
    sessions, claim, receipt, *, uncertain_reason="provider outcome unconfirmed"
):
    request = claim.request
    with sessions.begin() as db:
        job = db.get(
            ExecutionJob, (request.tenant_id, request.request_id), with_for_update=True
        )
        if (
            job is None
            or job.status != "executing"
            or job.claim_token != claim.token
            or job.provider_id != claim.provider_id
        ):
            raise ExecutionError("execution claim unavailable")
        ledger, action = _snapshot(db, job)
        if request != RefundRequest(
            job.tenant_id, job.request_id, action.order, action.amount
        ):
            raise ExecutionError("execution claim changed")
        db.get(Order, (job.tenant_id, job.order_id), with_for_update=True)
        valid_receipt = (
            isinstance(receipt, RefundReceipt)
            and receipt.request == request
            and isinstance(receipt.provider_reference, UUID)
            and receipt.status in ("succeeded", "rejected")
        )
        if valid_receipt and job.provider_id is not None:
            # Different orders/tenants may receive the same malformed reference
            # concurrently. Serialize reference assignment before the uniqueness check.
            if db.get_bind().dialect.name == "postgresql":
                db.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {
                        "key": f"provider-receipt:{job.provider_id}:{receipt.provider_reference}"
                    },
                )
            duplicate = db.scalar(
                select(ExecutionJob.request_id)
                .where(
                    ExecutionJob.provider_id == job.provider_id,
                    ExecutionJob.provider_reference == receipt.provider_reference,
                )
                .limit(1)
            )
            if duplicate is not None:
                valid_receipt = False
                uncertain_reason = "provider reference already assigned"
        if valid_receipt:
            job.provider_reference = receipt.provider_reference
            if receipt.status == "succeeded":
                db.add(
                    Refund(
                        tenant_id=job.tenant_id,
                        request_id=job.request_id,
                        order_id=job.order_id,
                        amount=job.amount,
                    )
                )
                job.status = "succeeded"
            else:
                job.status = "failed"
            reason = f"provider {receipt.status}"
        else:
            job.status = "uncertain"
            reason = uncertain_reason
        ledger.execution_status = job.status
        _audit(
            db,
            ledger,
            job,
            claim.actor_role,
            claim.policy_id,
            reason,
            source=claim.source,
        )
        return _outcome(job)


def execute_next(sessions, provider: PaymentProvider) -> ExecutionOutcome | None:
    claim = claim_next(sessions, provider_id=_provider_id(provider))
    if claim is None or isinstance(claim, ExecutionOutcome):
        return claim
    try:
        receipt = _provider_call(
            provider, claim, lambda: provider.refund(claim.request)
        )
    # Provider errors cannot prove whether an external refund happened.
    except Exception:  # noqa: BLE001
        receipt = None
    return _finish(sessions, claim, receipt)


def _provider_call(provider, claim, operation):
    if _provider_id(provider) != claim.provider_id:
        raise ExecutionError("provider identity changed before operation")
    result = operation()
    if _provider_id(provider) != claim.provider_id:
        raise ExecutionError("provider identity changed during operation")
    return result


def _claim_recovery(sessions, tenant_id, request_id, provider_id):
    with sessions.begin() as db:
        job = db.get(ExecutionJob, (tenant_id, request_id), with_for_update=True)
        if job is None:
            raise ExecutionError("execution job unavailable")
        ledger, action = _snapshot(db, job)
        if job.status in ("succeeded", "failed"):
            return _outcome(job)
        if job.status not in ("executing", "uncertain"):
            raise ExecutionError("execution job is not recoverable")
        if job.provider_id != provider_id or job.attempt_count < 1:
            raise ExecutionError("original provider identity unavailable or changed")
        now = datetime.now(UTC)
        if job.status == "executing":
            claimed_at = (
                job.claimed_at.replace(tzinfo=UTC)
                if job.claimed_at.tzinfo is None
                else job.claimed_at
            )
            if now - claimed_at < STALE_CLAIM:
                raise ExecutionError("execution claim is still active")
        db.get(Order, (tenant_id, job.order_id), with_for_update=True)
        if _other_executing(db, job):
            raise ExecutionError("another execution is active on this order")
        actor = db.get(Actor, (tenant_id, ledger.actor_id))
        request = RefundRequest(tenant_id, request_id, action.order, action.amount)
        job.claim_token = uuid4()
        job.claimed_at = datetime.now(UTC)
        job.status = ledger.execution_status = "executing"
        _audit(
            db,
            ledger,
            job,
            actor.role,
            ledger.policy_version_id,
            "provider lookup claimed",
            source="reconciliation_worker",
        )
        return Claim(
            request,
            job.claim_token,
            actor.role,
            ledger.policy_version_id,
            provider_id,
            "reconciliation_worker",
        )


def _authorize_retry(sessions, claim):
    request = claim.request
    with sessions.begin() as db:
        job = db.get(
            ExecutionJob, (request.tenant_id, request.request_id), with_for_update=True
        )
        if (
            job is None
            or job.status != "executing"
            or job.claim_token != claim.token
            or job.provider_id != claim.provider_id
        ):
            raise ExecutionError("reconciliation claim unavailable")
        actor, tenant_active = _actor(db, job)
        ledger, action = _snapshot(db, job)
        if request != RefundRequest(
            job.tenant_id, job.request_id, action.order, action.amount
        ):
            raise ExecutionError("execution claim changed")
        policy_id, reason = _authorize(db, job, ledger, action, actor, tenant_active)
        if job.attempt_count >= MAX_ATTEMPTS:
            reason = "provider retry limit reached"
        if reason is None and _other_executing(db, job):
            reason = "another execution is active on this order"
        if reason is not None:
            # A blocked retry does not prove the original action failed.
            job.status = ledger.execution_status = "uncertain"
            _audit(db, ledger, job, actor.role, policy_id, reason, source=claim.source)
            return _outcome(job)
        job.attempt_count += 1
        job.claimed_at = datetime.now(UTC)
        _audit(
            db,
            ledger,
            job,
            actor.role,
            policy_id,
            "authorized same-key provider retry",
            source=claim.source,
        )
        return Claim(
            request, claim.token, actor.role, policy_id, claim.provider_id, claim.source
        )


def reconcile_execution(
    sessions,
    provider: PaymentProvider,
    tenant_id: UUID,
    request_id: str,
    *,
    retry_if_missing=False,
) -> ExecutionOutcome:
    """Verify a known provider's receipt. Retry only by explicit operator opt-in."""
    claim = _claim_recovery(sessions, tenant_id, request_id, _provider_id(provider))
    if isinstance(claim, ExecutionOutcome):
        return claim
    try:
        receipt = _provider_call(
            provider, claim, lambda: provider.lookup_refund(tenant_id, request_id)
        )
    except Exception:  # noqa: BLE001 - an unavailable lookup proves nothing.
        return _finish(
            sessions, claim, None, uncertain_reason="provider lookup unavailable"
        )
    if receipt is not None:
        return _finish(sessions, claim, receipt)
    if (
        retry_if_missing is not True
        or getattr(provider, "supports_idempotent_retry", False) is not True
    ):
        return _finish(
            sessions,
            claim,
            None,
            uncertain_reason="provider receipt missing; retry not authorized",
        )
    claim = _authorize_retry(sessions, claim)
    if isinstance(claim, ExecutionOutcome):
        return claim
    try:
        receipt = _provider_call(
            provider, claim, lambda: provider.refund(claim.request)
        )
    except Exception:  # noqa: BLE001 - an ambiguous retry retains the reservation.
        receipt = None
    return _finish(sessions, claim, receipt)
