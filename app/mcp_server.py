"""Trusted local stdio MCP server, scoped to a domain or legacy refund tool."""

import argparse
import asyncio
import json
import os
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError

from app.host_intent import HostIntent, add_intent_arguments, intent_from_args
from app.schemas.actions import MAX_AMOUNT, Action
from app.schemas.catalog import DOMAINS, domain_of, tool_specs
from app.sdk import (
    AgentGuardClient,
    GatewayCallError,
    LoopbackToolTransport,
    PreparedAction,
    PreparedTool,
    ToolClient,
)

DEFAULT_PENDING = Path(__file__).resolve().parents[1] / "mcp_state" / "pending.json"
TOOL_NAME = "propose_refund"
TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "order": {"type": "string", "minLength": 1, "maxLength": 128},
        "amount": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_AMOUNT,
            "description": "Integer AED fils",
        },
    },
    "required": ["order", "amount"],
    "additionalProperties": False,
}


class RecoveryRequired(RuntimeError):
    pass


class PendingCheckpoint:
    """A host-side recovery gate, separate from the primary database trace store."""

    def __init__(self, path: Path = DEFAULT_PENDING):
        self.path = path

    @contextmanager
    def exclusive(self):
        """Serialize an active submission and operator recovery across processes."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a+b") as lock:
            if os.name == "nt":
                import msvcrt

                if lock.tell() == 0:
                    lock.write(b"\0")
                    lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                try:
                    yield
                finally:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    yield
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def claim(self, prepared: PreparedAction):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.path.open("xb") as file:
                file.write(prepared.model_dump_json().encode("utf-8"))
                file.flush()
                os.fsync(file.fileno())
        except FileExistsError as exc:
            raise RecoveryRequired("A prior MCP action requires recovery") from exc

    def read(self) -> PreparedAction:
        with self.path.open("rb") as file:
            data = file.read(4097)
        if len(data) > 4096:
            raise RecoveryRequired("Invalid recovery checkpoint")
        try:
            prepared = PreparedAction.model_validate_json(data)
        except ValidationError as exc:
            raise RecoveryRequired("Invalid recovery checkpoint") from exc
        if prepared.tool != "refund":
            raise RecoveryRequired("Invalid recovery checkpoint")
        return prepared

    def release(self, prepared: PreparedAction):
        if self.read() != prepared:
            raise RecoveryRequired("Recovery checkpoint changed")
        self.path.unlink()


class RefundDispatcher:
    def __init__(
        self, gateway: AgentGuardClient, checkpoint: PendingCheckpoint, *, intent=None
    ):
        self.gateway = gateway
        self.checkpoint = checkpoint
        self.intent = HostIntent() if intent is None else intent
        if not isinstance(self.intent, HostIntent):
            raise TypeError("trusted host intent required")

    def intent_for(self, tool, arguments):
        return self.intent

    def advertises(self, tool):
        return self.intent.allows_tool(tool)

    def call(self, name: str, arguments: object) -> dict:
        if (
            name != TOOL_NAME
            or not isinstance(arguments, dict)
            or set(arguments) != {"order", "amount"}
        ):
            return {
                "status": "invalid_proposal",
                "reason": "Unknown tool or unexpected arguments",
            }
        try:
            action = Action(tool="refund", **arguments)
        except ValidationError:
            return {"status": "invalid_proposal", "reason": "Invalid refund arguments"}
        intent = self.intent_for("issue_refund", arguments)
        if not intent.permits("issue_refund", arguments):
            return {
                "status": "intent_denied",
                "reason": "Refund differs from trusted host intent",
            }
        prepared = self.gateway.prepare_action(action, request_id=intent.key())
        return self._claim_submit(prepared)

    def _claim_submit(self, prepared):
        outcome = None
        claimed = False
        try:
            with self.checkpoint.exclusive():
                self.checkpoint.claim(prepared)
                claimed = True
                outcome = self._submit(prepared)
        except (OSError, RecoveryRequired):
            if outcome is not None:
                return {**outcome, "recovery_required": True}
            if claimed:
                return {
                    "status": "gateway_unconfirmed",
                    "request_id": prepared.request_id,
                    "recovery_required": True,
                }
            return {
                "status": "recovery_required",
                "reason": "Pending action or checkpoint unavailable; no new action submitted",
            }
        return outcome

    def _submit(self, prepared: PreparedAction) -> dict:
        try:
            result = self.gateway.submit(prepared)
        except GatewayCallError:
            return {
                "status": "gateway_unconfirmed",
                "request_id": prepared.request_id,
                "recovery_required": True,
            }
        recovery_required = result.execution_status == "uncertain" or (
            result.decision != "deny" and result.execution_status is None
        )
        if not recovery_required:
            try:
                self.checkpoint.release(prepared)
            except (OSError, RecoveryRequired):
                recovery_required = True
        return {
            "status": "gateway_result",
            "request_id": prepared.request_id,
            "result": result.model_dump(mode="json", exclude_none=True),
            "recovery_required": recovery_required,
        }

    def recover(self) -> dict:
        """Trusted operator only, after stopping the MCP server; no new key."""
        outcome = None
        try:
            with self.checkpoint.exclusive():
                prepared = self.checkpoint.read()
                outcome = self._submit(prepared)
        except FileNotFoundError:
            return {"status": "no_pending_action"}
        except (OSError, RecoveryRequired):
            if outcome is not None:
                return {**outcome, "recovery_required": True}
            return {
                "status": "recovery_required",
                "reason": "Checkpoint unavailable; investigate before submitting",
            }
        return outcome


class ToolCheckpointRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    scope: str
    prepared: PreparedTool


class DomainCheckpoint(PendingCheckpoint):
    def __init__(self, path, domain, scope):
        super().__init__(path)
        self.domain, self.scope = domain, scope

    def claim(self, prepared):
        if domain_of(prepared.tool) != self.domain:
            raise RecoveryRequired("wrong domain")
        super().claim(ToolCheckpointRecord(scope=self.scope, prepared=prepared))

    def read(self):
        with self.path.open("rb") as file:
            data = file.read(65537)
        try:
            if len(data) > 65536:
                raise ValueError("too large")
            record = ToolCheckpointRecord.model_validate_json(data)
            if (
                record.scope != self.scope
                or domain_of(record.prepared.tool) != self.domain
            ):
                raise ValueError("scope mismatch")
        except (ValueError, StopIteration, RecursionError) as exc:
            raise RecoveryRequired(
                "Invalid or wrong-scope recovery checkpoint"
            ) from exc
        return record.prepared


class DomainDispatcher(RefundDispatcher):
    def __init__(self, domain, gateway, checkpoint, *, intent=None):
        super().__init__(gateway, checkpoint, intent=intent)
        self.domain = domain
        self.intent.validate_domain(domain)
        self.specs = tool_specs(domain)

    def call(self, name, arguments):
        if not isinstance(arguments, dict) or name not in {
            spec["name"] for spec in self.specs
        }:
            return {
                "status": "invalid_proposal",
                "reason": "Unknown or out-of-scope tool",
            }
        try:
            intent = self.intent_for(name, arguments)
            prepared = self.gateway.prepare_tool(
                name, arguments, request_id=intent.key()
            )
        except (ValueError, TypeError, RecursionError):
            return {"status": "invalid_proposal", "reason": "Invalid tool arguments"}
        if not intent.permits(prepared.tool, prepared.arguments):
            return {
                "status": "intent_denied",
                "reason": "Proposal differs from trusted host intent",
            }
        return self._claim_submit(prepared)


def create_mcp_server(dispatcher: RefundDispatcher):
    # Use the official Python SDK's v1 low-level handlers so the complete raw
    # argument object is validated; unknown fields cannot be silently dropped.
    from mcp.server.lowlevel import Server
    from mcp.types import CallToolResult, TextContent, Tool

    server = Server("AgentGuard")

    @server.list_tools()
    async def list_tools():
        if isinstance(dispatcher, DomainDispatcher):
            return [
                Tool(
                    name=spec["name"],
                    description=spec["description"]
                    + " Never retry an unconfirmed action; trusted operator recovery only.",
                    inputSchema=spec["input_schema"],
                )
                for spec in dispatcher.specs
                if dispatcher.advertises(spec["name"])
            ]
        if not dispatcher.advertises("issue_refund"):
            return []
        return [
            Tool(
                name=TOOL_NAME,
                description="Propose one refund in integer AED fils. AgentGuard decides permissions and execution. Never repeat an unconfirmed action; a trusted operator must recover it.",
                inputSchema=TOOL_SCHEMA,
            )
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        result = await asyncio.to_thread(dispatcher.call, name, arguments)
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(result))],
            isError=result["status"] != "gateway_result",
        )

    return server


async def serve_stdio(dispatcher: RefundDispatcher):
    from mcp.server.stdio import stdio_server

    server = create_mcp_server(dispatcher)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream, server.create_initialization_options()
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--recover",
        action="store_true",
        help="Trusted operator: stop MCP server first, then retry pending action with its original key",
    )
    parser.add_argument("--domain", choices=DOMAINS)
    parser.add_argument("--request-id")
    add_intent_arguments(parser)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--tenant-id", type=UUID, default=UUID(int=101))
    parser.add_argument("--actor-id", type=UUID, default=UUID(int=102))
    args = parser.parse_args(argv)
    try:
        intent = intent_from_args(args, require_request_id=True)
        if args.domain:
            intent.validate_domain(args.domain)
        elif intent.mode == "exact" and intent.tool != "issue_refund":
            raise ValueError("legacy MCP tool requires issue_refund intent")
    except (ValueError, TypeError) as exc:
        parser.error(str(exc))
    if args.domain:
        transport = LoopbackToolTransport(
            port=args.port, tenant_id=args.tenant_id, actor_id=args.actor_id
        )
        scope = f"{args.domain}:{transport.host}:{transport.port}:{args.tenant_id}:{args.actor_id}"
        # The legacy demo and its v2 modes share a recovery gate; switching
        # protocols must not bypass an unresolved action for the same identity.
        path = (
            DEFAULT_PENDING
            if (args.tenant_id, args.actor_id) == (UUID(int=101), UUID(int=102))
            else DEFAULT_PENDING.parent
            / f"v2-{args.tenant_id.hex}-{args.actor_id.hex}.json"
        )
        dispatcher = DomainDispatcher(
            args.domain,
            ToolClient(transport),
            DomainCheckpoint(path, args.domain, scope),
            intent=intent,
        )
    else:
        if (
            args.port != 8000
            or args.tenant_id != UUID(int=101)
            or args.actor_id != UUID(int=102)
        ):
            parser.error("Custom identity or port requires --domain")
        dispatcher = RefundDispatcher(
            AgentGuardClient(), PendingCheckpoint(), intent=intent
        )
    if args.recover:
        result = dispatcher.recover()
        print(json.dumps(result, indent=2))
        return int(
            result.get("recovery_required", False)
            or result["status"] == "recovery_required"
        )
    try:
        asyncio.run(serve_stdio(dispatcher))
    except ModuleNotFoundError as exc:
        if exc.name != "mcp":
            raise
        parser.exit(2, "Install the official MCP SDK: uv sync\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
