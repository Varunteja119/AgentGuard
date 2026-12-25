"""Validated policy configuration; monetary amounts are integer AED fils."""

from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_serializer,
)

from app.schemas.tools import OtherToolName

Role = Annotated[str, StringConstraints(max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")]


class RolePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    allowed_roles: list[Role] = Field(min_length=1)

    @field_validator("allowed_roles")
    @classmethod
    def unique_roles(cls, roles: list[str]) -> list[str]:
        if len(roles) != len(set(roles)):
            raise ValueError("roles must be unique")
        return roles


class ToolPolicy(RolePolicy):
    """Common per-tool authorization rules; domain safeguards are separate."""

    require_approval: bool


class RefundPolicy(RolePolicy):
    automatic_cumulative_limit: int = Field(ge=0, le=2**63 - 1)
    require_approval_above_limit: bool

    @field_validator("require_approval_above_limit")
    @classmethod
    def require_review(cls, enabled: bool) -> bool:
        if not enabled:
            raise ValueError("approval above the automatic limit is mandatory")
        return enabled


class FinancePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    max_expense_amount: int = Field(gt=0, le=2**63 - 1)
    payment_budget: int = Field(ge=0, le=2**63 - 1)


class PolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: int = Field(gt=0, le=2**31 - 1)
    currency: Literal["AED"]
    refund: RefundPolicy
    tools: dict[OtherToolName, ToolPolicy] | None = None
    finance: FinancePolicy | None = None

    @field_validator("tools")
    @classmethod
    def explicit_tools_mapping(cls, value):
        if value is None:
            raise ValueError("tools must be a mapping when specified")
        return value

    @field_validator("finance")
    @classmethod
    def explicit_finance(cls, value):
        if value is None:
            raise ValueError("finance must be a mapping when specified")
        return value

    @model_serializer(mode="wrap")
    def legacy_compatible_dump(self, handler):
        data = handler(self)
        if self.tools is None:
            data.pop("tools", None)
        if self.finance is None:
            data.pop("finance", None)
        return data
