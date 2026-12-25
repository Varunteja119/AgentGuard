"""Pure, deterministic authorization of proposed refunds (no execution)."""

from dataclasses import dataclass
from uuid import UUID

from pydantic import ValidationError

from app.schemas.actions import MAX_AMOUNT, Action, Result
from app.schemas.policies import PolicyConfig
from app.services.policies import POLICY_ADMIN_ROLE, ActivePolicy

APPROVER_ROLE = "approver"


@dataclass(frozen=True)
class ActorContext:
    tenant_id: UUID
    role: str
    actor_active: bool
    tenant_active: bool
    actor_id: UUID | None = None


@dataclass(frozen=True)
class OrderSnapshot:
    tenant_id: UUID
    order_id: str
    currency: str
    paid_amount: int
    refunded_amount: int


def role_allowed(role: str, config: PolicyConfig) -> bool:
    return (
        role not in (POLICY_ADMIN_ROLE, APPROVER_ROLE)
        and role in config.refund.allowed_roles
    )


def authorize_tool_policy(
    actor: ActorContext, tool: str, policy: ActivePolicy | None
) -> Result:
    """Common policy gate for future non-refund handlers, not resource authorization."""
    if actor.actor_active is not True or actor.tenant_active is not True:
        return Result(decision="deny", reason="identity unavailable")
    if policy is None or policy.tenant_id != actor.tenant_id:
        return Result(decision="deny", reason="policy unavailable")
    try:
        config = PolicyConfig.model_validate(policy.config.model_dump(warnings=False))
    except ValidationError:
        return Result(decision="deny", reason="invalid policy")
    rule = (config.tools or {}).get(tool)
    if rule is None:
        return Result(decision="deny", reason="tool policy unavailable")
    if (
        actor.role in (POLICY_ADMIN_ROLE, APPROVER_ROLE)
        or actor.role not in rule.allowed_roles
    ):
        return Result(decision="deny", reason="role")
    if rule.require_approval:
        return Result(decision="review", reason="tool approval required")
    return Result(decision="allow", reason="tool policy permits")


def evaluate_refund(
    *,
    actor: ActorContext,
    action: Action,
    order: OrderSnapshot | None,
    policy: ActivePolicy | None,
) -> Result:
    """Evaluate against trusted identity, persisted policy and locked order state."""
    if actor.actor_active is not True or actor.tenant_active is not True:
        return Result(decision="deny", reason="identity unavailable")
    if policy is None or policy.tenant_id != actor.tenant_id:
        return Result(decision="deny", reason="policy unavailable")
    try:
        config = PolicyConfig.model_validate(policy.config.model_dump(warnings=False))
    except ValidationError:
        return Result(decision="deny", reason="invalid policy")

    if not role_allowed(actor.role, config):
        return Result(decision="deny", reason="role")
    try:
        action = Action.model_validate(action.model_dump(warnings=False))
    except ValidationError:
        return Result(decision="deny", reason="invalid action")
    if action.tool != "refund":
        return Result(decision="deny", reason="tool")
    if (
        order is None
        or order.tenant_id != actor.tenant_id
        or order.order_id != action.order
    ):
        return Result(decision="deny", reason="order unavailable")
    if order.currency != config.currency:
        return Result(decision="deny", reason="unsupported currency")

    paid, refunded = order.paid_amount, order.refunded_amount
    if (
        type(paid) is not int
        or type(refunded) is not int
        or not 0 < paid <= MAX_AMOUNT
        or not 0 <= refunded <= paid
    ):
        return Result(decision="deny", reason="invalid order state")
    cumulative = refunded + action.amount
    if cumulative > paid:
        return Result(decision="deny", reason="exceeds payment")
    if cumulative > config.refund.automatic_cumulative_limit:
        return Result(decision="review", reason="cumulative limit")
    return Result(decision="allow", reason="within limit")
