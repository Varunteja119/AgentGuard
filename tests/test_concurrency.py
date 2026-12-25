"""PostgreSQL only. Each test owns a fresh schema shared across its connections."""

import os
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Barrier, Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.schema import CreateSchema, DropSchema

from app.database import create_db_engine, session_factory
from app.models import (
    ActionLedger,
    Actor,
    Approval,
    AuditLog,
    Base,
    ExecutionJob,
    Order,
    PolicyVersion,
    Refund,
    Tenant,
)
from app.schemas.actions import Action
from app.schemas.policies import PolicyConfig
from app.services.approvals import (
    ApprovalError,
    approve,
    cancel,
    list_pending_approvals,
    reject,
)
from app.services.execution import ExecutionError, execute_next, reconcile_execution
from app.services.payment_provider import (
    MockOutcome,
    MockPaymentProvider,
    RefundReceipt,
)
from app.services.policies import publish_policy
from app.services.postgres import Identity, evaluate, submit_action

pytestmark = pytest.mark.skipif(
    os.getenv("AGENTGUARD_TEST_POSTGRES") != "1",
    reason="requires PostgreSQL and schema creation privileges",
)
SHOP = Identity(uuid4(), uuid4())
OTHER = Identity(uuid4(), uuid4())
SHOP_ADMIN = Identity(SHOP.tenant_id, uuid4())
OTHER_ADMIN = Identity(OTHER.tenant_id, uuid4())


def policy_config(version=1, limit=10000, roles=None):
    return PolicyConfig.model_validate(
        {
            "version": version,
            "currency": "AED",
            "refund": {
                "allowed_roles": ["support"] if roles is None else roles,
                "automatic_cumulative_limit": limit,
                "require_approval_above_limit": True,
            },
        }
    )


@pytest.fixture
def sessions():
    engine = create_db_engine()
    schema = "ag_test_" + uuid4().hex
    isolated = engine.execution_options(schema_translate_map={None: schema})
    factory = session_factory(isolated)
    try:
        with isolated.begin() as conn:
            conn.execute(CreateSchema(schema))
            Base.metadata.create_all(conn, checkfirst=False)
        try:
            with factory.begin() as db:
                for who, admin in ((SHOP, SHOP_ADMIN), (OTHER, OTHER_ADMIN)):
                    tenant = who.tenant_id
                    db.add(Tenant(tenant_id=tenant, name="Test"))
                    db.flush()
                    db.add(
                        Actor(
                            tenant_id=tenant,
                            actor_id=who.actor_id,
                            name="Test",
                            role="support",
                            actor_type="human",
                        )
                    )
                    db.add(
                        Actor(
                            tenant_id=tenant,
                            actor_id=admin.actor_id,
                            name="Admin",
                            role="policy_admin",
                            actor_type="human",
                        )
                    )
                    for order in ("A", "B"):
                        db.add(
                            Order(
                                tenant_id=tenant,
                                order_id=order,
                                paid_amount=30000,
                                currency="AED",
                            )
                        )
                    db.flush()
                    publish_policy(db, admin, policy_config())
            yield factory
        finally:
            with engine.begin() as conn:
                conn.execute(DropSchema(schema, cascade=True))
    finally:
        engine.dispose()


def overlap(factory, who, key, order, *, blocked):
    """Hold the first refund open. Observe a real lock wait or an independent commit."""
    ready = Queue()

    def second():
        with factory.begin() as db:
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            ready.put(db.scalar(text("SELECT pg_backend_pid()")))
            return evaluate(
                db, who, key, Action(tool="refund", order=order, amount=8000)
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        with factory.begin() as first:
            action = Action(tool="refund", order="A", amount=8000)
            assert evaluate(first, SHOP, "one", action).decision == "allow"
            first.flush()
            future = pool.submit(second)
            pid = ready.get(timeout=10)
            if blocked:
                deadline = monotonic() + 8
                query = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
                while not first.scalar(query, {"pid": pid}):
                    if future.done():
                        pytest.fail(f"Unexpected early completion: {future.result()}")
                    if monotonic() >= deadline:
                        pytest.fail("Second connection did not wait on the first")
                    sleep(0.02)
            else:
                # Require completion before the first transaction releases its locks.
                assert future.result(timeout=8).decision == "allow"
        return future.result(timeout=10).decision


def rows(factory, model):
    with factory() as db:
        return db.scalars(select(model)).all()


def action_audits(factory):
    return [row for row in rows(factory, AuditLog) if row.request_id is not None]


def test_same_key(sessions):
    assert overlap(sessions, SHOP, "one", "A", blocked=True) == "replay"
    assert len(rows(sessions, Refund)) == len(rows(sessions, ActionLedger)) == 1
    assert sorted(a.decision for a in action_audits(sessions)) == ["allow", "replay"]


def test_cumulative_limit(sessions):
    assert overlap(sessions, SHOP, "two", "A", blocked=True) == "review"
    assert [r.amount for r in rows(sessions, Refund)] == [8000]
    (approval,) = rows(sessions, Approval)
    assert (approval.request_id, approval.status) == ("two", "pending")


def test_independent_tenants(sessions):
    overlap(sessions, OTHER, "one", "A", blocked=False)
    assert {r.tenant_id for r in rows(sessions, Refund)} == {
        SHOP.tenant_id,
        OTHER.tenant_id,
    }


def test_independent_orders(sessions):
    overlap(sessions, SHOP, "two", "B", blocked=False)
    assert {r.order_id for r in rows(sessions, Refund)} == {"A", "B"}


def test_rollback_and_retry(sessions):
    action = Action(tool="refund", order="A", amount=8000)

    def interrupt(db):
        db.flush()
        for model in (ActionLedger, Refund):
            assert db.scalar(select(model)) is not None
        assert (
            db.scalar(select(AuditLog).where(AuditLog.request_id == "one")) is not None
        )
        raise RuntimeError("interrupted before commit")

    event.listen(sessions, "before_commit", interrupt)
    try:
        with pytest.raises(RuntimeError, match="interrupted before commit"):
            submit_action(sessions, SHOP, "one", action)
    finally:
        event.remove(sessions, "before_commit", interrupt)
    for model in (ActionLedger, Refund):
        assert not rows(sessions, model)
    assert not action_audits(sessions)
    assert submit_action(sessions, SHOP, "one", action).decision == "allow"
    assert len(rows(sessions, Refund)) == 1


def test_policy_publication_serializes(sessions):
    admin = SHOP_ADMIN
    policy = policy_config(2)
    ready = Queue()

    def second():
        with sessions.begin() as db:
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            ready.put(db.scalar(text("SELECT pg_backend_pid()")))
            return publish_policy(db, admin, policy)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with sessions.begin() as first:
            result = publish_policy(first, admin, policy)
            future = pool.submit(second)
            pid = ready.get(timeout=10)
            deadline = monotonic() + 8
            query = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
            while not first.scalar(query, {"pid": pid}):
                if future.done() or monotonic() >= deadline:
                    pytest.fail(
                        "Concurrent policy publication did not wait on the tenant lock"
                    )
                sleep(0.02)
        assert future.result(timeout=10) == result
    assert len(rows(sessions, PolicyVersion)) == 3
    assert len(rows(sessions, AuditLog)) == 3


def test_policy_update_waits_for_action(sessions):
    ready = Queue()

    def update():
        with sessions.begin() as db:
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            ready.put(db.scalar(text("SELECT pg_backend_pid()")))
            return publish_policy(db, SHOP_ADMIN, policy_config(2, 5000))

    action = Action(tool="refund", order="A", amount=8000)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with sessions.begin() as first:
            assert evaluate(first, SHOP, "one", action).decision == "allow"
            first.flush()
            future = pool.submit(update)
            pid = ready.get(timeout=10)
            deadline = monotonic() + 8
            query = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
            while not first.scalar(query, {"pid": pid}):
                if future.done() or monotonic() >= deadline:
                    pytest.fail("Policy update did not wait for the in-flight action")
                sleep(0.02)
        v2 = future.result(timeout=10).policy_version_id
    assert submit_action(sessions, SHOP, "one", action).decision == "replay"
    second = Action(tool="refund", order="B", amount=8000)
    assert submit_action(sessions, SHOP, "two", second).decision == "review"
    with sessions() as db:
        assert db.get(ActionLedger, (SHOP.tenant_id, "one")).policy_version_id != v2
        assert db.get(ActionLedger, (SHOP.tenant_id, "two")).policy_version_id == v2


def test_action_waits_for_policy_update(sessions):
    ready = Queue()
    action = Action(tool="refund", order="A", amount=8000)

    def submit():
        with sessions.begin() as db:
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            ready.put(db.scalar(text("SELECT pg_backend_pid()")))
            return evaluate(db, SHOP, "one", action)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with sessions.begin() as first:
            v2 = publish_policy(
                first, SHOP_ADMIN, policy_config(2, 5000)
            ).policy_version_id
            future = pool.submit(submit)
            pid = ready.get(timeout=10)
            deadline = monotonic() + 8
            query = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
            while not first.scalar(query, {"pid": pid}):
                if future.done() or monotonic() >= deadline:
                    pytest.fail("Action did not wait for the policy publication")
                sleep(0.02)
        assert future.result(timeout=10).decision == "review"
    with sessions() as db:
        assert db.get(ActionLedger, (SHOP.tenant_id, "one")).policy_version_id == v2
        assert db.scalar(select(Refund)) is None


def prepare_reviews(factory, amounts):
    reviewer = Identity(SHOP.tenant_id, uuid4())
    with factory.begin() as db:
        db.add(
            Actor(
                tenant_id=reviewer.tenant_id,
                actor_id=reviewer.actor_id,
                name="Reviewer",
                actor_type="human",
                role="approver",
            )
        )
    for index, amount in enumerate(amounts):
        assert (
            submit_action(
                factory,
                SHOP,
                f"review-{index}",
                Action(tool="refund", order="A", amount=amount),
            ).decision
            == "review"
        )
    pending = sorted(
        list_pending_approvals(factory, reviewer), key=lambda row: row.request_id
    )
    return reviewer, pending


def overlap_operations(factory, first_action, second_action, *, blocked=True):
    ready = Queue()

    def worker():
        with factory.begin() as db:
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            ready.put(db.scalar(text("SELECT pg_backend_pid()")))
            return second_action(db)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with factory.begin() as db:
            first_action(db)
            db.flush()
            future = pool.submit(worker)
            pid = ready.get(timeout=10)
            if blocked:
                query = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
                deadline = monotonic() + 8
                while not db.scalar(query, {"pid": pid}):
                    if future.done() or monotonic() >= deadline:
                        pytest.fail(
                            "Concurrent operation did not wait on the transaction lock"
                        )
                    sleep(0.02)
            else:
                return future.result(timeout=8)
        return future.result(timeout=10)


def overlap_review(factory, reviewer, first_action, second):
    return overlap_operations(
        factory,
        first_action,
        lambda db: approve(
            db, reviewer, second.approval_id, expected_payload_hash=second.payload_hash
        ),
    )


def test_concurrent_same_approval_executes_once(sessions):
    reviewer, (pending,) = prepare_reviews(sessions, [15000])

    def first(db):
        result = approve(
            db,
            reviewer,
            pending.approval_id,
            expected_payload_hash=pending.payload_hash,
        )
        assert result.status == "approved" and not result.replayed

    result = overlap_review(sessions, reviewer, first, pending)
    assert result.status == "approved" and result.replayed
    assert len(rows(sessions, Refund)) == 1
    assert (
        len([a for a in action_audits(sessions) if a.event_type == "approval_executed"])
        == 1
    )


def test_concurrent_distinct_approvals_share_order_balance(sessions):
    reviewer, (first_pending, second_pending) = prepare_reviews(
        sessions, [20000, 20000]
    )

    def first(db):
        assert (
            approve(
                db,
                reviewer,
                first_pending.approval_id,
                expected_payload_hash=first_pending.payload_hash,
            ).status
            == "approved"
        )

    result = overlap_review(sessions, reviewer, first, second_pending)
    assert (result.status, result.reason) == ("pending", "exceeds payment")
    assert [refund.amount for refund in rows(sessions, Refund)] == [20000]


def test_automatic_refund_and_approval_share_order_balance(sessions):
    reviewer, (pending,) = prepare_reviews(sessions, [25000])

    def first(db):
        assert (
            evaluate(
                db, SHOP, "automatic", Action(tool="refund", order="A", amount=10000)
            ).decision
            == "allow"
        )

    result = overlap_review(sessions, reviewer, first, pending)
    assert (result.status, result.reason) == ("pending", "exceeds payment")
    assert [refund.amount for refund in rows(sessions, Refund)] == [10000]


@pytest.mark.parametrize("status", ["cancelled", "rejected"])
def test_terminal_transition_wins_against_approval(sessions, status):
    reviewer, (pending,) = prepare_reviews(sessions, [15000])

    def first(db):
        if status == "cancelled":
            result = cancel(db, SHOP, pending.approval_id, reason="Withdrawn")
        else:
            result = reject(
                db,
                reviewer,
                pending.approval_id,
                expected_payload_hash=pending.payload_hash,
                reason="Not required",
            )
        assert result.status == status

    result = overlap_review(sessions, reviewer, first, pending)
    assert (result.status, result.replayed) == (status, True)
    assert rows(sessions, Refund) == []
    assert rows(sessions, ActionLedger)[0].execution_status == "not_executed"
    assert (
        len(
            [a for a in action_audits(sessions) if a.event_type == f"approval_{status}"]
        )
        == 1
    )


@pytest.mark.parametrize("status", ["cancelled", "rejected"])
def test_approval_wins_against_late_terminal_transition(sessions, status):
    reviewer, (pending,) = prepare_reviews(sessions, [15000])

    def first(db):
        assert (
            approve(
                db,
                reviewer,
                pending.approval_id,
                expected_payload_hash=pending.payload_hash,
            ).status
            == "approved"
        )

    def second(db):
        if status == "cancelled":
            return cancel(db, SHOP, pending.approval_id, reason="Withdrawn")
        return reject(
            db,
            reviewer,
            pending.approval_id,
            expected_payload_hash=pending.payload_hash,
            reason="Not required",
        )

    result = overlap_operations(sessions, first, second)
    assert (result.status, result.execution_status, result.replayed) == (
        "approved",
        "succeeded",
        True,
    )
    assert [refund.amount for refund in rows(sessions, Refund)] == [15000]
    assert not [
        a for a in action_audits(sessions) if a.event_type == f"approval_{status}"
    ]


def test_policy_revocation_beats_approval(sessions):
    reviewer, (pending,) = prepare_reviews(sessions, [15000])

    def first(db):
        publish_policy(db, SHOP_ADMIN, policy_config(2, roles=["guest"]))

    result = overlap_review(sessions, reviewer, first, pending)
    assert (result.status, result.reason) == ("pending", "role")
    assert rows(sessions, Refund) == []
    policy = next(
        row
        for row in rows(sessions, PolicyVersion)
        if row.tenant_id == SHOP.tenant_id and row.version == 2
    )
    audit = next(
        row for row in action_audits(sessions) if row.event_type == "approval_blocked"
    )
    assert audit.policy_version_id == policy.policy_version_id


@pytest.mark.parametrize("target", ["requester", "reviewer", "tenant"])
def test_deactivation_beats_approval(sessions, target):
    reviewer, (pending,) = prepare_reviews(sessions, [15000])

    def first(db):
        if target == "tenant":
            db.get(Tenant, SHOP.tenant_id).is_active = False
        else:
            who = SHOP if target == "requester" else reviewer
            db.get(Actor, (who.tenant_id, who.actor_id)).is_active = False

    if target == "requester":
        result = overlap_review(sessions, reviewer, first, pending)
        assert (result.status, result.reason) == ("pending", "identity unavailable")
    else:
        with pytest.raises(ApprovalError, match="review unauthorized"):
            overlap_review(sessions, reviewer, first, pending)
    assert rows(sessions, Refund) == []


@pytest.mark.parametrize("target", ["policy", "requester", "reviewer"])
def test_approval_holds_authorization_until_commit(sessions, target):
    reviewer, (pending,) = prepare_reviews(sessions, [15000])

    def first(db):
        assert (
            approve(
                db,
                reviewer,
                pending.approval_id,
                expected_payload_hash=pending.payload_hash,
            ).status
            == "approved"
        )

    def second(db):
        if target == "policy":
            publish_policy(db, SHOP_ADMIN, policy_config(2, roles=["guest"]))
        else:
            who = SHOP if target == "requester" else reviewer
            db.get(Actor, (who.tenant_id, who.actor_id)).is_active = False
            db.flush()

    overlap_operations(sessions, first, second)
    assert [refund.amount for refund in rows(sessions, Refund)] == [15000]
    audit = next(
        row for row in action_audits(sessions) if row.event_type == "approval_executed"
    )
    assert audit.policy_version_id == pending.policy_version_id


def test_different_order_approvals_can_commit_independently(sessions):
    reviewer, (first_pending,) = prepare_reviews(sessions, [15000])
    assert (
        submit_action(
            sessions, SHOP, "order-b", Action(tool="refund", order="B", amount=15000)
        ).decision
        == "review"
    )
    second_pending = next(
        row
        for row in list_pending_approvals(sessions, reviewer)
        if row.request_id == "order-b"
    )

    def first(db):
        assert (
            approve(
                db,
                reviewer,
                first_pending.approval_id,
                expected_payload_hash=first_pending.payload_hash,
            ).status
            == "approved"
        )

    def second(db):
        return approve(
            db,
            reviewer,
            second_pending.approval_id,
            expected_payload_hash=second_pending.payload_hash,
        )

    result = overlap_operations(sessions, first, second, blocked=False)
    assert result.status == "approved"
    assert {r.order_id for r in rows(sessions, Refund)} == {"A", "B"}


def test_concurrent_queued_worker_claim(sessions):
    assert (
        submit_action(
            sessions,
            SHOP,
            "queue",
            Action(tool="refund", order="A", amount=8000),
            queued=True,
        ).execution_status
        == "pending"
    )
    provider = MockPaymentProvider()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: execute_next(sessions, provider), range(4)))
    assert [result.status for result in results if result is not None] == ["succeeded"]
    assert len(rows(sessions, Refund)) == 1
    assert rows(sessions, ExecutionJob)[0].status == "succeeded"


def test_concurrent_queued_reservation(sessions):
    def first(db):
        assert (
            evaluate(
                db,
                SHOP,
                "queued",
                Action(tool="refund", order="A", amount=8000),
                queued=True,
            ).decision
            == "allow"
        )

    def second(db):
        return evaluate(
            db,
            SHOP,
            "other",
            Action(tool="refund", order="A", amount=3000),
            queued=True,
        )

    assert overlap_operations(sessions, first, second).decision == "review"
    assert len(rows(sessions, ExecutionJob)) == 1


def test_concurrent_reconciliation_claim(sessions):
    submit_action(
        sessions,
        SHOP,
        "recover",
        Action(tool="refund", order="A", amount=8000),
        queued=True,
    )
    entered, proceed = Event(), Event()

    class Provider(MockPaymentProvider):
        def refund(self, request):
            return super().refund(request, outcome=MockOutcome.TIMEOUT_AFTER)

        def lookup_refund(self, tenant_id, request_id):
            entered.set()
            assert proceed.wait(timeout=10)
            return super().lookup_refund(tenant_id, request_id)

    provider = Provider()
    assert execute_next(sessions, provider).status == "uncertain"
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            reconcile_execution, sessions, provider, SHOP.tenant_id, "recover"
        )
        try:
            assert entered.wait(timeout=10)
            with pytest.raises(ExecutionError, match="still active"):
                reconcile_execution(
                    sessions, provider, SHOP.tenant_id, "recover", retry_if_missing=True
                )
        finally:
            proceed.set()
        assert future.result(timeout=10).status == "succeeded"
    assert len(rows(sessions, Refund)) == 1


def test_concurrent_duplicate_provider_reference_across_tenants(sessions):
    for identity in (SHOP, OTHER):
        result = submit_action(
            sessions,
            identity,
            "duplicate-ref",
            Action(tool="refund", order="A", amount=5000),
            queued=True,
        )
        assert result.execution_status == "pending"
    barrier = Barrier(2, timeout=10)

    class DuplicateProvider(MockPaymentProvider):
        reference = uuid4()

        def refund(self, request):
            barrier.wait()
            return RefundReceipt(request, self.reference, "succeeded")

    provider = DuplicateProvider()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: execute_next(sessions, provider), range(2)))
    assert sorted(result.status for result in results) == ["succeeded", "uncertain"]
    assert len(rows(sessions, Refund)) == 1


def test_provider_call_does_not_hold_database_order_lock(sessions):
    submit_action(
        sessions,
        SHOP,
        "queued",
        Action(tool="refund", order="A", amount=8000),
        queued=True,
    )
    entered, proceed = Event(), Event()

    class BlockingProvider(MockPaymentProvider):
        def refund(self, request):
            entered.set()
            assert proceed.wait(timeout=10)
            return super().refund(request)

    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = pool.submit(execute_next, sessions, BlockingProvider())
        try:
            assert entered.wait(timeout=10)
            other = pool.submit(
                submit_action,
                sessions,
                SHOP,
                "exceeds-reserved",
                Action(tool="refund", order="A", amount=25000),
                queued=True,
            )
            assert other.result(timeout=5).decision == "deny"
        finally:
            proceed.set()
        assert worker.result(timeout=10).status == "succeeded"
