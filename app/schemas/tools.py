"""Generic tool-call envelope and the agreed, not-yet-enabled tool catalog."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.actions import MAX_AMOUNT, ToolCommand

OtherToolName = Literal[
    "get_order",
    "cancel_order",
    "update_address",
    "send_email",
    "read_document",
    "share_document",
    "export_data",
    "get_expense",
    "submit_expense",
    "approve_expense",
    "process_payment",
]

TOOL_CATALOG = {
    "ecommerce": ("get_order", "issue_refund", "cancel_order", "update_address"),
    "communication": ("send_email", "read_document", "share_document", "export_data"),
    "finance": ("get_expense", "submit_expense", "approve_expense", "process_payment"),
}


class ToolProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tool: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    arguments: dict[str, object]


class OrderArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    order: str = Field(pattern=r"\S", max_length=128)

    @field_validator("order")
    @classmethod
    def printable_order(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("identifier must contain only printable characters")
        return value


class RefundArguments(OrderArguments):
    amount: int = Field(gt=0, le=MAX_AMOUNT)


class OrderChangeArguments(OrderArguments):
    expected_version: int = Field(gt=0, lt=2**31 - 1)


class AddressArguments(OrderChangeArguments):
    address: str = Field(pattern=r"\S", max_length=500)

    @field_validator("address")
    @classmethod
    def printable_address(cls, value: str) -> str:
        if not value.isprintable() or value != value.strip():
            raise ValueError("address must be printable with no surrounding whitespace")
        return value


class GetOrderCommand(ToolCommand, OrderArguments):
    tool: Literal["get_order"] = "get_order"


class CancelOrderCommand(ToolCommand, OrderChangeArguments):
    tool: Literal["cancel_order"] = "cancel_order"


class UpdateAddressCommand(ToolCommand, AddressArguments):
    tool: Literal["update_address"] = "update_address"


class OrderResultData(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    order: str
    status: Literal["unknown", "processing", "shipped", "delivered", "cancelled"]
    version: int = Field(gt=0, le=2**31 - 1)
    paid_amount: int = Field(gt=0, le=MAX_AMOUNT)
    currency: str = Field(min_length=3, max_length=3)
