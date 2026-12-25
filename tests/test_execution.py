from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from test_approvals import setup_review
from test_gateway import policy_config, setup_shop

from app.main import create_app
from app.models import ActionLedger, Actor, AuditLog, Base, ExecutionJob, Refund
from app.schemas.actions import Action
from app.services.approvals import approve_approval
from app.services.durable_provider import DurableMockPaymentProvider
from app.services.execution import (
    Claim,
    ExecutionError,
    _finish,
    claim_next,
    execute_next,
    reconcile_execution,
)
from app.services.payment_provider import (
    MockOutcome,
    MockPaymentProvider,
    RefundReceipt,
    RefundRequest,
)
from app.services.policies import publish_policy
from app.services.postgres import payload_digest, submit_action


@pytest.fixture
def sessions():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    with engine.begin() as db:
        db.exec_driver_sql("PRAGMA foreign_keys=ON")
        Base.metadata.create_all(db)
    try:
        yield sessionmaker(engine)
    finally:
        engine.dispose()


def action(amount=8000):
    return Action(tool="refund", order="A", amount=amount)


def send(sessions, who, key="job", amount=8000):
    return submit_action(sessions, who, key, action(amount), queued=True)


class FaultProvider(MockPaymentProvider):
    def __init__(self, outcome):
        super().__init__()
        self.outcome = outcome

    def refund(self, request):
        return super().refund(request, outcome=self.outcome)


def test_queued_api_and_worker(sessions):
    requester, *_ = setup_shop(sessions)
    with TestClient(
        create_app(
            sessions=sessions, auth_required=False, identity=requester, queued=True
        )
    ) as client:
        response = client.post(
            "/v1/actions",
            json=action().model_dump(),
            headers={"Idempotency-Key": "job"},
        )
        assert response.json()["execution_status"] == "pending"
    with sessions() as db:
        assert db.scalar(select(Refund)) is None
        assert db.get(ExecutionJob, (requester.tenant_id, "job")).status == "pending"
    assert send(sessions, requester).decision == "replay"
    assert execute_next(sessions, MockPaymentProvider()).status == "succeeded"
    assert send(sessions, requester).execution_status == "succeeded"
    assert execute_next(sessions, MockPaymentProvider()) is None
    with sessions() as db:
        assert len(db.scalars(select(Refund)).all()) == 1
        assert (
            db.get(ExecutionJob, (requester.tenant_id, "job")).provider_reference
            is not None
        )
        events = db.scalars(select(AuditLog.event_type)).all()
        assert "execution_executing" in events and "execution_succeeded" in events


def test_reserved_amount_blocks_overpayment(sessions):
    who, *_ = setup_shop(sessions, limit=30000)
    assert send(sessions, who, amount=20000).execution_status == "pending"
    assert submit_action(sessions, who, "other", action(10001)).decision == "deny"
    assert send(sessions, who, "other2", 10000).decision == "allow"
    provider = MockPaymentProvider()
    assert execute_next(sessions, provider).status == "succeeded"
    assert execute_next(sessions, provider).status == "succeeded"
    assert send(sessions, who, "extra", 1).decision == "deny"


def test_queued_approval(sessions):
    requester, reviewer, _, approval_id = setup_review(sessions)
    digest = payload_digest(action(15000).model_dump())
    assert execute_next(sessions, MockPaymentProvider()) is None
    result = approve_approval(
        sessions, reviewer, approval_id, expected_payload_hash=digest, queued=True
    )
    assert (result.status, result.execution_status) == ("approved", "pending")
    assert send(sessions, requester, "review", 15000).execution_status == "pending"
    assert approve_approval(
        sessions, reviewer, approval_id, expected_payload_hash=digest
    ).replayed
    assert execute_next(sessions, MockPaymentProvider()).status == "succeeded"
    assert (
        approve_approval(
            sessions, reviewer, approval_id, expected_payload_hash=digest
        ).execution_status
        == "succeeded"
    )


@pytest.mark.parametrize(
    "outcome,expected",
    [
        (MockOutcome.REJECT, "failed"),
        (MockOutcome.TIMEOUT_BEFORE, "uncertain"),
        (MockOutcome.TIMEOUT_AFTER, "uncertain"),
    ],
)
def test_failed_or_uncertain(sessions, outcome, expected):
    who, *_ = setup_shop(sessions, limit=30000)
    send(sessions, who, amount=20000)
    provider = FaultProvider(outcome)
    assert execute_next(sessions, provider).status == expected
    assert send(sessions, who, amount=20000).execution_status == expected
    assert execute_next(sessions, provider) is None
    with sessions() as db:
        assert db.scalar(select(Refund)) is None
    assert send(sessions, who, "other", 20000).decision == (
        "allow" if expected == "failed" else "deny"
    )


def test_claim_survives_worker_interruption(sessions):
    who, *_ = setup_shop(sessions, limit=30000)
    send(sessions, who, amount=20000)
    provider_id = uuid4()
    claim = claim_next(sessions, provider_id=provider_id)
    assert isinstance(claim, Claim)
    assert send(sessions, who, amount=20000).execution_status == "executing"
    assert claim_next(sessions, provider_id=provider_id) is None
    assert send(sessions, who, "other", 20000).decision == "deny"


def test_same_order_waits_while_other_order_can_execute(sessions):
    who, *_ = setup_shop(sessions, limit=30000)
    send(sessions, who, "first", 5000)
    send(sessions, who, "second", 5000)
    with sessions.begin() as db:
        from app.models import Order

        db.add(
            Order(
                tenant_id=who.tenant_id, order_id="B", paid_amount=30000, currency="AED"
            )
        )
    submit_action(
        sessions,
        who,
        "third",
        Action(tool="refund", order="B", amount=5000),
        queued=True,
    )
    provider_id = uuid4()
    first = claim_next(sessions, provider_id=provider_id)
    assert first.request.order_id == "A"
    second = claim_next(sessions, provider_id=provider_id)
    assert second.request.order_id == "B"
    assert claim_next(sessions, provider_id=provider_id) is None


def test_deactivation_blocks_provider(sessions):
    who, *_ = setup_shop(sessions)
    send(sessions, who)
    with sessions.begin() as db:
        db.get(Actor, (who.tenant_id, who.actor_id)).is_active = False
    provider = MockPaymentProvider()
    assert execute_next(sessions, provider).status == "failed"
    assert provider.lookup_refund(who.tenant_id, "job") is None


def test_invalid_receipt_is_uncertain(sessions):
    who, *_ = setup_shop(sessions)
    send(sessions, who)

    class WrongReceiptProvider(MockPaymentProvider):
        def refund(self, request):
            return replace(
                super().refund(request), request=replace(request, amount=100)
            )

    assert execute_next(sessions, WrongReceiptProvider()).status == "uncertain"


def test_inconsistent_job_blocked(sessions):
    who, *_ = setup_shop(sessions)
    send(sessions, who)
    with sessions.begin() as db:
        db.get(ExecutionJob, (who.tenant_id, "job")).amount = 1
    assert send(sessions, who).decision == "deny"
    with pytest.raises(ExecutionError, match="invalid execution state"):
        execute_next(sessions, MockPaymentProvider())
    with sessions() as db:
        assert (
            db.get(ActionLedger, (who.tenant_id, "job")).execution_status == "pending"
        )


def reconcile(sessions, provider, who, *, retry=False):
    return reconcile_execution(
        sessions, provider, who.tenant_id, "job", retry_if_missing=retry
    )


def test_reconcile_receipt_after_provider_restart(sessions, tmp_path):
    who, *_ = setup_shop(sessions)
    send(sessions, who)
    path = tmp_path / "payment.sqlite3"

    class LostResponse(DurableMockPaymentProvider):
        def refund(self, request):
            return super().refund(request, outcome=MockOutcome.TIMEOUT_AFTER)

    assert execute_next(sessions, LostResponse(path)).status == "uncertain"
    provider = DurableMockPaymentProvider(path)
    assert reconcile(sessions, provider, who).status == "succeeded"
    assert reconcile(sessions, provider, who).status == "succeeded"
    with sessions() as db:
        assert db.get(ExecutionJob, (who.tenant_id, "job")).attempt_count == 1
        assert len(db.scalars(select(Refund)).all()) == 1
        assert (
            "reconciliation_succeeded" in db.scalars(select(AuditLog.event_type)).all()
        )


def test_missing_receipt_requires_explicit_retry(sessions):
    who, *_ = setup_shop(sessions)
    send(sessions, who)
    provider = FaultProvider(MockOutcome.TIMEOUT_BEFORE)
    assert execute_next(sessions, provider).status == "uncertain"
    provider.outcome = MockOutcome.SUCCESS
    assert reconcile(sessions, provider, who).status == "uncertain"
    assert provider.lookup_refund(who.tenant_id, "job") is None
    assert reconcile(sessions, provider, who, retry=True).status == "succeeded"
    with sessions() as db:
        assert db.get(ExecutionJob, (who.tenant_id, "job")).attempt_count == 2


def test_retry_limit(sessions):
    who, *_ = setup_shop(sessions, limit=30000)
    send(sessions, who, amount=20000)
    provider = FaultProvider(MockOutcome.TIMEOUT_BEFORE)
    assert execute_next(sessions, provider).status == "uncertain"
    for _ in range(2):
        assert reconcile(sessions, provider, who, retry=True).status == "uncertain"
    provider.outcome = MockOutcome.SUCCESS
    assert reconcile(sessions, provider, who, retry=True).status == "uncertain"
    assert provider.lookup_refund(who.tenant_id, "job") is None
    assert send(sessions, who, "new", 20000).decision == "deny"
    with sessions() as db:
        assert db.get(ExecutionJob, (who.tenant_id, "job")).attempt_count == 3


@pytest.mark.parametrize("mode", ["lookup_error", "unsupported_retry", "wrong_receipt"])
def test_unreliable_lookup_never_retries(sessions, mode):
    who, *_ = setup_shop(sessions)
    send(sessions, who)

    class Provider(FaultProvider):
        def lookup_refund(self, tenant_id, request_id):
            if mode == "lookup_error":
                raise TimeoutError("lookup unavailable")
            if mode == "wrong_receipt":
                return RefundReceipt(
                    RefundRequest(tenant_id, request_id, "B", 1), uuid4(), "succeeded"
                )
            return None

    provider = Provider(MockOutcome.TIMEOUT_BEFORE)
    if mode == "unsupported_retry":
        provider.supports_idempotent_retry = False
    execute_next(sessions, provider)
    provider.outcome = MockOutcome.SUCCESS
    assert reconcile(sessions, provider, who, retry=True).status == "uncertain"
    assert MockPaymentProvider.lookup_refund(provider, who.tenant_id, "job") is None
    with sessions() as db:
        assert db.get(ExecutionJob, (who.tenant_id, "job")).attempt_count == 1


def test_stale_claim_reconciled_and_old_worker_fenced(sessions):
    who, *_ = setup_shop(sessions)
    send(sessions, who)
    provider = MockPaymentProvider()
    claim = claim_next(sessions, provider_id=provider.provider_id)
    receipt = provider.refund(claim.request)
    with pytest.raises(ExecutionError, match="still active"):
        reconcile(sessions, provider, who)
    with sessions.begin() as db:
        db.get(ExecutionJob, (who.tenant_id, "job")).claimed_at = datetime.now(
            UTC
        ) - timedelta(minutes=11)
    assert reconcile(sessions, provider, who).status == "succeeded"
    with pytest.raises(ExecutionError, match="claim unavailable"):
        _finish(sessions, claim, receipt)
    with sessions() as db:
        assert len(db.scalars(select(Refund)).all()) == 1


def test_recovery_refuses_different_provider(sessions):
    who, *_ = setup_shop(sessions)
    send(sessions, who)
    execute_next(sessions, FaultProvider(MockOutcome.TIMEOUT_AFTER))
    wrong = MockPaymentProvider()
    with pytest.raises(ExecutionError, match="provider identity"):
        reconcile(sessions, wrong, who, retry=True)
    assert wrong.lookup_refund(who.tenant_id, "job") is None
    assert send(sessions, who).execution_status == "uncertain"


@pytest.mark.parametrize(
    "fault, expected",
    [
        (MockOutcome.TIMEOUT_BEFORE, "uncertain"),
        (MockOutcome.TIMEOUT_AFTER, "succeeded"),
    ],
)
def test_recovery_after_actor_deactivation(sessions, fault, expected):
    who, *_ = setup_shop(sessions)
    send(sessions, who)
    provider = FaultProvider(fault)
    execute_next(sessions, provider)
    with sessions.begin() as db:
        db.get(Actor, (who.tenant_id, who.actor_id)).is_active = False
    provider.outcome = MockOutcome.SUCCESS
    assert reconcile(sessions, provider, who, retry=True).status == expected
    with sessions() as db:
        job = db.get(ExecutionJob, (who.tenant_id, "job"))
        assert job.attempt_count == 1


def test_unbound_legacy_claim_cannot_be_retried(sessions):
    who, *_ = setup_shop(sessions)
    send(sessions, who)
    claim_next(sessions, provider_id=uuid4())
    with sessions.begin() as db:
        db.get(ExecutionJob, (who.tenant_id, "job")).provider_id = None
        db.get(ExecutionJob, (who.tenant_id, "job")).claimed_at = datetime.now(
            UTC
        ) - timedelta(minutes=11)
    with pytest.raises(ExecutionError, match="provider identity"):
        reconcile(sessions, MockPaymentProvider(), who, retry=True)


def test_duplicate_provider_reference_not_counted_twice(sessions):
    who, *_ = setup_shop(sessions, limit=30000)
    send(sessions, who, "first", 5000)
    send(sessions, who, "second", 5000)

    class DuplicateReferenceProvider(MockPaymentProvider):
        reference = uuid4()

        def refund(self, request):
            return RefundReceipt(request, self.reference, "succeeded")

    provider = DuplicateReferenceProvider()
    assert execute_next(sessions, provider).status == "succeeded"
    assert execute_next(sessions, provider).status == "uncertain"
    with sessions() as db:
        assert len(db.scalars(select(Refund)).all()) == 1


def test_enqueue_rolls_back_if_audit_write_fails(sessions):
    who, *_ = setup_shop(sessions)

    def fail_audit(db, *_):
        if any(isinstance(row, AuditLog) and row.request_id == "job" for row in db.new):
            raise RuntimeError("audit write failed")

    event.listen(sessions.class_, "before_flush", fail_audit)
    try:
        with pytest.raises(RuntimeError, match="audit write failed"):
            send(sessions, who)
    finally:
        event.remove(sessions.class_, "before_flush", fail_audit)
    with sessions() as db:
        assert db.get(ActionLedger, (who.tenant_id, "job")) is None
        assert db.get(ExecutionJob, (who.tenant_id, "job")) is None
    assert send(sessions, who).execution_status == "pending"


def test_provider_success_survives_local_commit_failure(sessions, tmp_path):
    who, *_ = setup_shop(sessions)
    send(sessions, who)
    path = tmp_path / "provider.sqlite3"
    provider = DurableMockPaymentProvider(path)

    def fail_finalization(db, *_):
        if any(isinstance(row, Refund) for row in db.new):
            raise RuntimeError("local commit failed")

    event.listen(sessions.class_, "before_flush", fail_finalization)
    try:
        with pytest.raises(RuntimeError, match="local commit failed"):
            execute_next(sessions, provider)
    finally:
        event.remove(sessions.class_, "before_flush", fail_finalization)
    assert provider.lookup_refund(who.tenant_id, "job").status == "succeeded"
    with sessions.begin() as db:
        job = db.get(ExecutionJob, (who.tenant_id, "job"))
        assert job.status == "executing"
        assert db.scalar(select(Refund)) is None
        assert (
            "execution_succeeded" not in db.scalars(select(AuditLog.event_type)).all()
        )
        job.claimed_at = datetime.now(UTC) - timedelta(minutes=11)
    assert (
        reconcile(sessions, DurableMockPaymentProvider(path), who).status == "succeeded"
    )
    with sessions() as db:
        job = db.get(ExecutionJob, (who.tenant_id, "job"))
        assert job.attempt_count == 1
        assert len(db.scalars(select(Refund)).all()) == 1


def test_late_original_worker_after_same_key_retry(sessions):
    who, *_ = setup_shop(sessions)
    send(sessions, who)
    provider = MockPaymentProvider()
    old = claim_next(sessions, provider_id=provider.provider_id)
    with sessions.begin() as db:
        db.get(ExecutionJob, (who.tenant_id, "job")).claimed_at = datetime.now(
            UTC
        ) - timedelta(minutes=11)
    assert reconcile(sessions, provider, who).status == "uncertain"
    assert reconcile(sessions, provider, who, retry=True).status == "succeeded"
    receipt = provider.lookup_refund(who.tenant_id, "job")
    assert provider.refund(old.request) == receipt
    with pytest.raises(ExecutionError, match="claim unavailable"):
        _finish(sessions, old, receipt)
    with sessions() as db:
        assert len(db.scalars(select(Refund)).all()) == 1
        assert db.get(ExecutionJob, (who.tenant_id, "job")).attempt_count == 2


def test_invalid_provider_identity_cannot_claim(sessions):
    who, *_ = setup_shop(sessions)
    send(sessions, who)
    with pytest.raises(ExecutionError, match="provider identity"):
        claim_next(sessions, provider_id=None)
    assert send(sessions, who).execution_status == "pending"


def test_provider_identity_changes_during_call(sessions):
    who, *_ = setup_shop(sessions)
    send(sessions, who)

    class DriftProvider(MockPaymentProvider):
        def refund(self, request):
            receipt = super().refund(request)
            self.provider_id = uuid4()
            return receipt

    provider = DriftProvider()
    assert execute_next(sessions, provider).status == "uncertain"
    with pytest.raises(ExecutionError, match="provider identity"):
        reconcile(sessions, provider, who, retry=True)
    with sessions() as db:
        assert db.scalar(select(Refund)) is None


def test_invalid_pending_attempt_metadata_blocks_replay(sessions):
    who, *_ = setup_shop(sessions)
    send(sessions, who)
    with sessions.begin() as db:
        db.get(ExecutionJob, (who.tenant_id, "job")).attempt_count = 1
    assert send(sessions, who).decision == "deny"
    provider = MockPaymentProvider()
    with pytest.raises(ExecutionError, match="invalid pending execution state"):
        execute_next(sessions, provider)
    assert provider.lookup_refund(who.tenant_id, "job") is None


@pytest.mark.parametrize(
    "fault, expected",
    [
        (MockOutcome.TIMEOUT_BEFORE, "uncertain"),
        (MockOutcome.TIMEOUT_AFTER, "succeeded"),
    ],
)
def test_policy_change_blocks_retry_but_not_verified_receipt(sessions, fault, expected):
    who, _, _, admin = setup_shop(sessions)
    send(sessions, who)
    provider = FaultProvider(fault)
    execute_next(sessions, provider)
    with sessions.begin() as db:
        publish_policy(db, admin, policy_config(version=2, limit=0))
    provider.outcome = MockOutcome.SUCCESS
    assert reconcile(sessions, provider, who, retry=True).status == expected
    with sessions() as db:
        assert db.get(ExecutionJob, (who.tenant_id, "job")).attempt_count == 1


def test_reconciliation_is_tenant_scoped(sessions):
    who, *_ = setup_shop(sessions)
    other, *_ = setup_shop(sessions)
    send(sessions, who)
    send(sessions, other)
    provider = FaultProvider(MockOutcome.TIMEOUT_AFTER)
    assert execute_next(sessions, provider).status == "uncertain"
    assert execute_next(sessions, provider).status == "uncertain"
    assert reconcile(sessions, provider, who).status == "succeeded"
    assert send(sessions, other).execution_status == "uncertain"
    with sessions() as db:
        assert db.scalar(select(Refund)).tenant_id == who.tenant_id


def test_verified_rejection_releases_reservation(sessions):
    who, *_ = setup_shop(sessions, limit=30000)
    send(sessions, who, amount=20000)

    class LostRejection(MockPaymentProvider):
        def refund(self, request):
            super().refund(request, outcome=MockOutcome.REJECT)
            raise TimeoutError("response unavailable")

    provider = LostRejection()
    assert execute_next(sessions, provider).status == "uncertain"
    assert reconcile(sessions, provider, who, retry=True).status == "failed"
    assert send(sessions, who, "new", 20000).decision == "allow"
    with sessions() as db:
        assert db.get(ExecutionJob, (who.tenant_id, "job")).attempt_count == 1
        assert db.scalar(select(Refund)) is None


@pytest.mark.parametrize(
    "corruption", ["tenant", "request", "amount", "reference", "status"]
)
def test_invalid_lookup_receipt_never_confirms_or_retries(sessions, corruption):
    who, *_ = setup_shop(sessions)
    send(sessions, who)

    class WrongLookup(FaultProvider):
        def lookup_refund(self, tenant_id, request_id):
            request = RefundRequest(tenant_id, request_id, "A", 8000)
            if corruption == "tenant":
                request = replace(request, tenant_id=uuid4())
            elif corruption == "request":
                request = replace(request, request_id="other")
            elif corruption == "amount":
                request = replace(request, amount=1)
            return RefundReceipt(
                request,
                "invalid" if corruption == "reference" else uuid4(),
                "pending" if corruption == "status" else "succeeded",
            )

    provider = WrongLookup(MockOutcome.TIMEOUT_BEFORE)
    assert execute_next(sessions, provider).status == "uncertain"
    provider.outcome = MockOutcome.SUCCESS
    assert reconcile(sessions, provider, who, retry=True).status == "uncertain"
    assert MockPaymentProvider.lookup_refund(provider, who.tenant_id, "job") is None
    with sessions() as db:
        assert db.scalar(select(Refund)) is None
        assert db.get(ExecutionJob, (who.tenant_id, "job")).attempt_count == 1
