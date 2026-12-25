from dataclasses import replace
from uuid import uuid4

import pytest

from app.schemas.actions import Action
from app.schemas.policies import PolicyConfig
from app.services.policies import ActivePolicy
from app.services.policy_engine import ActorContext, OrderSnapshot, evaluate_refund

TENANT = uuid4()
OTHER = uuid4()
ACTOR = ActorContext(TENANT, "support", True, True)
ORDER = OrderSnapshot(TENANT, "A", "AED", 30000, 0)


def active(limit=10000, roles=None, tenant=TENANT):
    return ActivePolicy(
        uuid4(),
        tenant,
        PolicyConfig.model_validate(
            {
                "version": 1,
                "currency": "AED",
                "refund": {
                    "allowed_roles": ["support"] if roles is None else roles,
                    "automatic_cumulative_limit": limit,
                    "require_approval_above_limit": True,
                },
            }
        ),
    )


def evaluate(
    amount=5000, *, actor=ACTOR, order=ORDER, policy=None, tool="refund", order_id="A"
):
    return evaluate_refund(
        actor=actor,
        action=Action(tool=tool, order=order_id, amount=amount),
        order=order,
        policy=active() if policy is None else policy,
    )


@pytest.mark.parametrize(
    "paid,refunded,amount,limit,decision,reason",
    [
        (30000, 0, 9999, 10000, "allow", "within limit"),
        (30000, 0, 10000, 10000, "allow", "within limit"),
        (30000, 0, 10001, 10000, "review", "cumulative limit"),
        (30000, 8000, 2000, 10000, "allow", "within limit"),
        (30000, 8000, 2001, 10000, "review", "cumulative limit"),
        (30000, 10000, 20000, 10000, "review", "cumulative limit"),
        (30000, 10000, 20001, 10000, "deny", "exceeds payment"),
        (30000, 30000, 1, 100000, "deny", "exceeds payment"),
        (30000, 0, 30001, 100000, "deny", "exceeds payment"),
        (30000, 0, 1, 0, "review", "cumulative limit"),
        (1000, 0, 1000, 10000, "allow", "within limit"),
        (2**63 - 1, 2**63 - 2, 1, 2**63 - 1, "allow", "within limit"),
    ],
)
def test_policy_boundaries(paid, refunded, amount, limit, decision, reason):
    result = evaluate(
        amount,
        order=replace(ORDER, paid_amount=paid, refunded_amount=refunded),
        policy=active(limit),
    )
    assert (result.decision, result.reason) == (decision, reason)


@pytest.mark.parametrize(
    "actor,reason",
    [
        (replace(ACTOR, actor_active=False), "identity unavailable"),
        (replace(ACTOR, tenant_active=False), "identity unavailable"),
        (replace(ACTOR, role="guest"), "role"),
    ],
)
def test_identity_and_role(actor, reason):
    result = evaluate(actor=actor)
    assert (result.decision, result.reason) == ("deny", reason)


def test_configurable_roles_and_tenant_limits():
    role = replace(ACTOR, role="refund_specialist")
    assert evaluate(actor=role, policy=active(roles=[role.role])).decision == "allow"
    assert evaluate(policy=active(2500)).decision == "review"
    assert evaluate(policy=active(10000)).decision == "allow"


def test_policy_admin_cannot_refund():
    admin = replace(ACTOR, role="policy_admin")
    result = evaluate(actor=admin, policy=active(roles=["policy_admin"]))
    assert (result.decision, result.reason) == ("deny", "role")


def test_missing_or_foreign_policy():
    action = Action(tool="refund", order="A", amount=1000)
    for policy in (None, active(tenant=OTHER)):
        result = evaluate_refund(actor=ACTOR, action=action, order=ORDER, policy=policy)
        assert (result.decision, result.reason) == ("deny", "policy unavailable")


@pytest.mark.parametrize(
    "order,reason",
    [
        (None, "order unavailable"),
        (replace(ORDER, tenant_id=OTHER), "order unavailable"),
        (replace(ORDER, order_id="B"), "order unavailable"),
        (replace(ORDER, currency="USD"), "unsupported currency"),
        (replace(ORDER, paid_amount=0), "invalid order state"),
        (replace(ORDER, paid_amount=True), "invalid order state"),
        (replace(ORDER, paid_amount=2**63), "invalid order state"),
        (replace(ORDER, refunded_amount=-1), "invalid order state"),
        (replace(ORDER, refunded_amount=30001), "invalid order state"),
    ],
)
def test_invalid_order(order, reason):
    result = evaluate(order=order)
    assert (result.decision, result.reason) == ("deny", reason)


def test_tool_not_allowed():
    result = evaluate(tool="transfer")
    assert (result.decision, result.reason) == ("deny", "tool")


def test_mutated_policy_fails_closed():
    policy = active()
    policy.config.refund.require_approval_above_limit = False
    result = evaluate(policy=policy)
    assert (result.decision, result.reason) == ("deny", "invalid policy")


def test_mutated_action_fails_closed():
    action = Action(tool="refund", order="A", amount=5000)
    action.amount = -1
    result = evaluate_refund(actor=ACTOR, action=action, order=ORDER, policy=active())
    assert (result.decision, result.reason) == ("deny", "invalid action")


def test_amount_threshold_matrix():
    for paid in (1, 100, 10000, 30000):
        for refunded in {0, paid // 2, paid}:
            for limit in {0, 1, paid // 2, paid, paid + 1}:
                for amount in {1, max(1, paid - refunded), paid - refunded + 1}:
                    result = evaluate(
                        amount,
                        order=replace(
                            ORDER, paid_amount=paid, refunded_amount=refunded
                        ),
                        policy=active(limit),
                    )
                    cumulative = refunded + amount
                    expected = (
                        "deny"
                        if cumulative > paid
                        else "review"
                        if cumulative > limit
                        else "allow"
                    )
                    assert result.decision == expected
