"""Trusted tool registry. Planned tools are not executable until registered."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from types import MappingProxyType

from pydantic import BaseModel, ValidationError

from app.models import Actor, AuditLog
from app.schemas.actions import REQUEST_ID_PATTERN, Result, ToolCommand
from app.schemas.catalog import CATALOG, domain_of, normalize
from app.schemas.tools import TOOL_CATALOG, ToolProposal
from app.services.communication import submit_communication_tool
from app.services.database_traces import recorded_command_submit
from app.services.ecommerce import submit_order_tool
from app.services.finance import submit_finance_tool
from app.services.postgres import Identity, submit_action


@dataclass(frozen=True)
class ToolDefinition:
    public_name: str
    domain: str
    arguments_type: type[BaseModel]
    submit: Callable[..., Result]

    def command(self, arguments: dict) -> ToolCommand:
        return normalize(self.public_name, arguments)


def _submitter(name):
    if name == "issue_refund":
        return submit_action
    return {
        "ecommerce": submit_order_tool,
        "communication": submit_communication_tool,
        "finance": submit_finance_tool,
    }[domain_of(name)]


ENABLED_TOOLS = MappingProxyType(
    {
        name: ToolDefinition(name, domain_of(name), spec[0], _submitter(name))
        for name, spec in CATALOG.items()
    }
)


def available_tools() -> list[dict]:
    return [
        {
            "name": tool.public_name,
            "domain": tool.domain,
            "input_schema": tool.arguments_type.model_json_schema(),
        }
        for tool in ENABLED_TOOLS.values()
    ]


def _deny(sessions, identity, request_id, tool, reason):
    # No ledger FK for a proposal that never became a validated command.
    with sessions.begin() as db:
        actor = db.get(Actor, (identity.tenant_id, identity.actor_id))
        if actor is not None:
            db.add(
                AuditLog(
                    tenant_id=identity.tenant_id,
                    actor_id=identity.actor_id,
                    role_snapshot=actor.role,
                    event_type="tool_proposal_rejected",
                    decision="deny",
                    reason=reason,
                    event_metadata={"request_id": request_id, "tool": tool},
                )
            )
    return Result(decision="deny", reason=reason, execution_status="not_executed")


def dispatch_tool(
    sessions,
    identity: Identity,
    request_id: str,
    proposal: ToolProposal,
    *,
    queued=False,
) -> Result:
    if not isinstance(request_id, str) or not re.fullmatch(
        REQUEST_ID_PATTERN, request_id
    ):
        return Result(decision="deny", reason="invalid request ID")
    if not isinstance(proposal, ToolProposal):
        return Result(decision="deny", reason="invalid proposal")
    try:
        proposal = ToolProposal.model_validate(proposal.model_dump(warnings=False))
    except ValidationError:
        return Result(decision="deny", reason="invalid proposal")
    definition = ENABLED_TOOLS.get(proposal.tool)
    if definition is None:
        return _deny(sessions, identity, request_id, proposal.tool, "tool unavailable")
    try:
        action = definition.command(proposal.arguments)
    except ValidationError:
        return _deny(
            sessions, identity, request_id, proposal.tool, "invalid tool arguments"
        )
    return recorded_command_submit(
        sessions, identity, request_id, action, definition.submit, queued=queued
    )


def planned_tools() -> dict:
    return {domain: list(names) for domain, names in TOOL_CATALOG.items()}
