from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_AMOUNT = 2**63 - 1
REQUEST_ID_PATTERN = r"^[A-Za-z0-9._:-]{1,128}$"


class ToolCommand(BaseModel):
    """Canonical typed command used by the shared gateway transaction."""

    model_config = ConfigDict(extra="forbid", strict=True)
    tool: str = Field(pattern=r"\S", max_length=64)

    @field_validator("tool")
    @classmethod
    def printable_tool(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("identifier must contain only printable characters")
        return value


class Action(ToolCommand):
    """Legacy refund command; its serialized payload remains unchanged."""

    order: str = Field(pattern=r"\S", max_length=128)
    amount: int = Field(
        gt=0, le=MAX_AMOUNT, description="Integer fils (100 fils = AED 1)"
    )

    @field_validator("order")
    @classmethod
    def printable_identifier(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("identifier must contain only printable characters")
        return value


class Result(BaseModel):
    decision: Literal["allow", "deny", "review", "replay"]
    reason: str
    execution_status: (
        Literal[
            "not_executed", "pending", "executing", "succeeded", "failed", "uncertain"
        ]
        | None
    ) = None
    approval_status: (
        Literal["pending", "approved", "rejected", "expired", "cancelled"] | None
    ) = None
    approval_id: UUID | None = None
    trace_id: UUID | None = None
    trace_recording_status: Literal["recorded", "incomplete"] | None = None


class ToolResult(Result):
    """Generic API response without changing the legacy refund trace format."""

    data: dict[str, object] | None = None
