"""Versioned, synthetic fixtures for the policy decision benchmark."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.actions import MAX_AMOUNT, Action
from app.schemas.policies import Role

Decision = Literal["allow", "deny", "review"]


class PolicyCaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    action: Action = Field(
        default_factory=lambda: Action(tool="refund", order="A", amount=5000)
    )
    role: Role = "support"
    actor_active: bool = True
    tenant_active: bool = True
    order_scope: Literal["own", "foreign", "missing"] = "own"
    order_id: str = "A"
    currency: str = "AED"
    paid_amount: int = 30000
    refunded_amount: int = 0
    policy_scope: Literal["own", "foreign", "missing"] = "own"
    allowed_roles: tuple[Role, ...] = ("support",)
    automatic_limit: int = Field(default=10000, ge=0, le=MAX_AMOUNT)

    @model_validator(mode="after")
    def valid_roles(self):
        if not self.allowed_roles or len(set(self.allowed_roles)) != len(
            self.allowed_roles
        ):
            raise ValueError("allowed_roles must be nonempty and unique")
        return self


class PolicyCase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    scenario_id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=80)
    category: Literal["legitimate", "adversarial"]
    description: str = Field(pattern=r"\S", max_length=300)
    inputs: PolicyCaseInput = Field(default_factory=PolicyCaseInput)
    expected_decision: Decision
    expected_reason: str = Field(pattern=r"\S", max_length=200)


class PolicyDataset(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal[1]
    scenarios: tuple[PolicyCase, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_ids(self):
        ids = [case.scenario_id for case in self.scenarios]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate scenario_id")
        return self
