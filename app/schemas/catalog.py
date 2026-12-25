"""Pure public tool catalog shared by agent, SDK, MCP and gateway."""

from types import MappingProxyType

from app.schemas.actions import Action
from app.schemas.communication import (
    DocumentReceipt,
    EmailArguments,
    EmailReceipt,
    ExportArguments,
    ExportDataCommand,
    ExportReceipt,
    ReadArguments,
    ReadDocumentCommand,
    SendEmailCommand,
    ShareArguments,
    ShareDocumentCommand,
    ShareReceipt,
)
from app.schemas.finance import (
    ApproveExpenseCommand,
    ExpenseArguments,
    ExpenseData,
    ExpenseTransitionArguments,
    GetExpenseCommand,
    ProcessPaymentCommand,
    SubmitExpenseArguments,
    SubmitExpenseCommand,
)
from app.schemas.tools import (
    TOOL_CATALOG,
    AddressArguments,
    CancelOrderCommand,
    GetOrderCommand,
    OrderArguments,
    OrderChangeArguments,
    OrderResultData,
    RefundArguments,
    UpdateAddressCommand,
)

# (arguments model, canonical command, description, successful result data)
CATALOG = MappingProxyType(
    {
        "issue_refund": (
            RefundArguments,
            Action,
            "Propose refund for an order; amount is integer AED fils (100 per AED).",
            None,
        ),
        "get_order": (
            OrderArguments,
            GetOrderCommand,
            "Read an order's current details and version.",
            OrderResultData,
        ),
        "cancel_order": (
            OrderChangeArguments,
            CancelOrderCommand,
            "Propose cancellation using the known order version; no refund.",
            OrderResultData,
        ),
        "update_address": (
            AddressArguments,
            UpdateAddressCommand,
            "Propose an address change using the known order version.",
            OrderResultData,
        ),
        "send_email": (
            EmailArguments,
            SendEmailCommand,
            "Propose a local email to one known recipient.",
            EmailReceipt,
        ),
        "read_document": (
            ReadArguments,
            ReadDocumentCommand,
            "Read an authorized document by known document ID.",
            DocumentReceipt,
        ),
        "share_document": (
            ShareArguments,
            ShareDocumentCommand,
            "Propose sharing a known document version with an internal contact.",
            ShareReceipt,
        ),
        "export_data": (
            ExportArguments,
            ExportDataCommand,
            "Propose export of a known curated dataset and version.",
            ExportReceipt,
        ),
        "get_expense": (
            ExpenseArguments,
            GetExpenseCommand,
            "Read expense details and current version.",
            ExpenseData,
        ),
        "submit_expense": (
            SubmitExpenseArguments,
            SubmitExpenseCommand,
            "Propose an expense for a known beneficiary; amount is integer AED fils.",
            ExpenseData,
        ),
        "approve_expense": (
            ExpenseTransitionArguments,
            ApproveExpenseCommand,
            "Propose independent review of an expense; expected_amount is integer AED fils and all expected fields must match saved data.",
            ExpenseData,
        ),
        "process_payment": (
            ExpenseTransitionArguments,
            ProcessPaymentCommand,
            "Propose a simulated payment of an approved expense; expected_amount is integer AED fils and all expected fields must match saved data.",
            ExpenseData,
        ),
    }
)

DOMAINS = tuple(TOOL_CATALOG)


def domain_of(tool):
    return next(domain for domain, tools in TOOL_CATALOG.items() if tool in tools)


def normalize(tool, arguments):
    if tool not in CATALOG:
        raise ValueError("unknown tool")
    schema, command, _, _ = CATALOG[tool]
    args = schema.model_validate(arguments).model_dump()
    return command(tool="refund" if tool == "issue_refund" else tool, **args)


def public_proposal(payload):
    tool = "issue_refund" if payload.get("tool") == "refund" else payload.get("tool")
    arguments = {key: value for key, value in payload.items() if key != "tool"}
    command = normalize(tool, arguments)
    if command.model_dump() != payload:
        raise ValueError("invalid canonical payload")
    return tool, arguments


def tool_specs(domain):
    if domain not in TOOL_CATALOG:
        raise ValueError("unknown agent domain")
    return [
        {
            "name": name,
            "description": CATALOG[name][2],
            "input_schema": CATALOG[name][0].model_json_schema(),
        }
        for name in TOOL_CATALOG[domain]
    ]
