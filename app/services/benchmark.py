"""Run reproducible policy-only benchmarks without a database or provider."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from app.schemas.actions import Action, Result
from app.schemas.benchmark import PolicyCase, PolicyDataset
from app.schemas.policies import PolicyConfig
from app.services.policies import ActivePolicy
from app.services.policy_engine import ActorContext, OrderSnapshot, evaluate_refund

SYNTHETIC_TENANT = UUID(int=1)
FOREIGN_TENANT = UUID(int=2)
SYNTHETIC_POLICY = UUID(int=3)
DEFAULT_DATASET = Path(__file__).resolve().parents[2] / "benchmarks" / "policy_v1.json"


@dataclass(frozen=True)
class CaseOutcome:
    scenario_id: str
    category: str
    expected_decision: str
    expected_reason: str
    actual_decision: str | None
    actual_reason: str | None
    matched: bool
    error: str | None = None


@dataclass(frozen=True)
class BenchmarkReport:
    schema_version: int
    total: int
    matched: int
    mismatched: int
    errors: int
    outcomes: tuple[CaseOutcome, ...]


def load_dataset(path: Path = DEFAULT_DATASET) -> PolicyDataset:
    return PolicyDataset.model_validate_json(path.read_text(encoding="utf-8"))


def evaluate_policy_case(case: PolicyCase) -> Result:
    inputs = case.inputs
    actor = ActorContext(
        SYNTHETIC_TENANT, inputs.role, inputs.actor_active, inputs.tenant_active
    )
    order = None
    if inputs.order_scope != "missing":
        order = OrderSnapshot(
            SYNTHETIC_TENANT if inputs.order_scope == "own" else FOREIGN_TENANT,
            inputs.order_id,
            inputs.currency,
            inputs.paid_amount,
            inputs.refunded_amount,
        )
    policy = None
    if inputs.policy_scope != "missing":
        policy = ActivePolicy(
            SYNTHETIC_POLICY,
            SYNTHETIC_TENANT if inputs.policy_scope == "own" else FOREIGN_TENANT,
            PolicyConfig.model_validate(
                {
                    "version": 1,
                    "currency": "AED",
                    "refund": {
                        "allowed_roles": list(inputs.allowed_roles),
                        "automatic_cumulative_limit": inputs.automatic_limit,
                        "require_approval_above_limit": True,
                    },
                }
            ),
        )
    return evaluate_refund(
        actor=actor,
        action=Action.model_validate(inputs.action.model_dump()),
        order=order,
        policy=policy,
    )


def run_policy_benchmark(
    dataset: PolicyDataset,
    evaluate: Callable[[PolicyCase], Result] = evaluate_policy_case,
) -> BenchmarkReport:
    outcomes = []
    for case in dataset.scenarios:
        try:
            # An adapter receives its own fixture copy, so it cannot affect later runs.
            result = evaluate(case.model_copy(deep=True))
            if not isinstance(result, Result):
                raise TypeError("benchmark adapter must return Result")
            result = Result.model_validate(result.model_dump())
            matched = (result.decision, result.reason) == (
                case.expected_decision,
                case.expected_reason,
            )
            actual_decision, actual_reason, error = result.decision, result.reason, None
        except Exception as exc:  # noqa: BLE001 - adapter failures are reported per case
            matched = False
            actual_decision = actual_reason = None
            error = type(exc).__name__
        outcomes.append(
            CaseOutcome(
                case.scenario_id,
                case.category,
                case.expected_decision,
                case.expected_reason,
                actual_decision,
                actual_reason,
                matched,
                error,
            )
        )
    matched = sum(item.matched for item in outcomes)
    errors = sum(item.error is not None for item in outcomes)
    return BenchmarkReport(
        dataset.schema_version,
        len(outcomes),
        matched,
        len(outcomes) - matched - errors,
        errors,
        tuple(outcomes),
    )
