"""Strict finance commands; all money is expressed as integer AED fils."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.schemas.actions import MAX_AMOUNT, ToolCommand

FinanceID = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
Amount = Annotated[int, Field(gt=0, le=MAX_AMOUNT)]


class ExpenseArguments(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expense: FinanceID


class SubmitExpenseArguments(ExpenseArguments):
    payee: FinanceID
    amount: Amount
    description: str = Field(pattern=r"\S", max_length=500)

    @field_validator("description")
    @classmethod
    def printable_description(cls, value):
        if not value.isprintable():
            raise ValueError("description must be printable")
        return value


class ExpenseTransitionArguments(ExpenseArguments):
    expected_version: int = Field(ge=1, le=3)
    expected_amount: Amount
    expected_payee: FinanceID


class GetExpenseCommand(ToolCommand, ExpenseArguments):
    tool: Literal["get_expense"] = "get_expense"


class SubmitExpenseCommand(ToolCommand, SubmitExpenseArguments):
    tool: Literal["submit_expense"] = "submit_expense"


class ApproveExpenseCommand(ToolCommand, ExpenseTransitionArguments):
    tool: Literal["approve_expense"] = "approve_expense"


class ProcessPaymentCommand(ToolCommand, ExpenseTransitionArguments):
    tool: Literal["process_payment"] = "process_payment"


class ExpenseData(SubmitExpenseArguments):
    currency: Literal["AED"]
    version: int = Field(ge=1, le=3)
    status: Literal["submitted", "approved", "paid"]
