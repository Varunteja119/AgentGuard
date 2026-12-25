"""Trusted-host SDK for the local AgentGuard API; never calls payment tools."""

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException
from ipaddress import ip_address
from math import isfinite
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.schemas.actions import REQUEST_ID_PATTERN, Action, Result, ToolResult
from app.schemas.catalog import CATALOG, normalize

MAX_RESPONSE_BYTES = 32768
Transport = Callable[[str, dict], tuple[int, bytes]]


class PreparedAction(Action):
    """An immutable action and its host-issued key, reusable on a retry."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    request_id: str = Field(pattern=REQUEST_ID_PATTERN)


class GatewayCallError(RuntimeError):
    """No confirmed gateway result; retain the prepared action for a retry."""

    def __init__(self, request_id: str, message: str, *, status: int | None = None):
        super().__init__(message)
        self.request_id = request_id
        self.status = status


class _GatewayResult(Result):
    model_config = ConfigDict(extra="forbid", strict=True)


@dataclass(frozen=True)
class LoopbackTransport:
    """Direct HTTP to a local API; no proxies or redirect following."""

    host: str = "127.0.0.1"
    port: int = 8000
    timeout: float = 10.0
    api_key: str | None = field(
        default_factory=lambda: os.getenv("AGENTGUARD_API_KEY"),
        repr=False,
        kw_only=True,
    )

    def __post_init__(self):
        if type(self.host) is not str or not ip_address(self.host).is_loopback:
            raise ValueError(
                "AgentGuard loopback transport requires a loopback address"
            )
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("invalid port")
        if (
            type(self.timeout) not in (int, float)
            or not isfinite(self.timeout)
            or not 0 < self.timeout <= 60
        ):
            raise ValueError("timeout must be between 0 and 60 seconds")

    def auth_headers(self):
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def __call__(self, request_id: str, payload: dict) -> tuple[int, bytes]:
        action = Action.model_validate(payload)
        connection = HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            connection.request(
                "POST",
                "/v1/actions",
                body=action.model_dump_json().encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Idempotency-Key": request_id,
                    **self.auth_headers(),
                },
            )
            response = connection.getresponse()
            return response.status, response.read(MAX_RESPONSE_BYTES + 1)
        finally:
            connection.close()


class AgentGuardClient:
    """The trusted host owns this client and all idempotency keys."""

    def __init__(self, transport: Transport | None = None):
        self._transport = LoopbackTransport() if transport is None else transport

    @staticmethod
    def prepare_action(
        action: Action | dict, *, request_id: str | None = None
    ) -> PreparedAction:
        # Revalidate existing models too: they may have been mutated after creation.
        data = action.model_dump() if isinstance(action, Action) else action
        validated = Action.model_validate(data)
        return PreparedAction(
            **validated.model_dump(),
            request_id=uuid4().hex if request_id is None else request_id,
        )

    def submit(self, prepared: PreparedAction) -> Result:
        if not isinstance(prepared, PreparedAction):
            raise TypeError("submit requires a prepared action")
        prepared = PreparedAction.model_validate(prepared.model_dump())
        key = prepared.request_id
        try:
            response = self._transport(key, prepared.model_dump(exclude={"request_id"}))
        except (OSError, HTTPException) as exc:
            raise GatewayCallError(
                key, "Gateway transport failed; outcome unconfirmed"
            ) from exc
        if not isinstance(response, tuple) or len(response) != 2:
            raise GatewayCallError(key, "Invalid gateway response; outcome unconfirmed")
        status, body = response
        if type(status) is not int or status != 200:
            raise GatewayCallError(
                key,
                "Gateway did not confirm a result",
                status=status if type(status) is int else None,
            )
        if not isinstance(body, bytes) or len(body) > MAX_RESPONSE_BYTES:
            raise GatewayCallError(
                key, "Invalid gateway response; outcome unconfirmed", status=status
            )
        try:
            return _GatewayResult.model_validate_json(body)
        except ValidationError as exc:
            raise GatewayCallError(
                key, "Invalid gateway response; outcome unconfirmed", status=status
            ) from exc


class PreparedTool(BaseModel):
    """Immutable canonical arguments, with a host-generated request ID."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    tool: str
    arguments_json: str = Field(max_length=65536)
    request_id: str = Field(pattern=REQUEST_ID_PATTERN)

    @model_validator(mode="after")
    def canonical(self):
        args = json.loads(self.arguments_json)
        canonical = normalize(self.tool, args).model_dump(exclude={"tool"})
        if self.arguments_json != json.dumps(
            canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ):
            raise ValueError("arguments are not canonical")
        return self

    @property
    def arguments(self):
        return json.loads(self.arguments_json)

    def proposal(self):
        return {"tool": self.tool, "arguments": self.arguments}


class StrictToolResult(ToolResult):
    model_config = ConfigDict(extra="forbid", strict=True)


def validate_tool_result(tool, result):
    schema = CATALOG[tool][3]
    if result.data is not None:
        if (
            schema is None
            or result.decision not in ("allow", "replay")
            or result.execution_status != "succeeded"
        ):
            raise ValueError("unexpected tool data")
        schema.model_validate(result.data)
    elif (
        schema is not None
        and result.decision in ("allow", "replay")
        and result.execution_status == "succeeded"
    ):
        raise ValueError("successful local tool missing data")
    return result


@dataclass(frozen=True)
class LoopbackToolTransport(LoopbackTransport):
    tenant_id: UUID = field(default_factory=lambda: UUID(int=101))
    actor_id: UUID = field(default_factory=lambda: UUID(int=102))

    def __post_init__(self):
        super().__post_init__()
        if not isinstance(self.tenant_id, UUID) or not isinstance(self.actor_id, UUID):
            raise TypeError("trusted identity required")

    def __call__(self, request_id, payload):
        normalize(payload["tool"], payload["arguments"])
        connection = HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            connection.request(
                "POST",
                "/v2/actions",
                body=json.dumps(payload).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Idempotency-Key": request_id,
                    **self.auth_headers(),
                    "X-AgentGuard-Tenant": str(self.tenant_id),
                    "X-AgentGuard-Actor": str(self.actor_id),
                },
            )
            response = connection.getresponse()
            return response.status, response.read(MAX_RESPONSE_BYTES + 1)
        finally:
            connection.close()


class ToolClient:
    def __init__(self, transport=None):
        self._transport = LoopbackToolTransport() if transport is None else transport

    @staticmethod
    def prepare_tool(tool, arguments, *, request_id=None):
        canonical = normalize(tool, arguments).model_dump(exclude={"tool"})
        return PreparedTool(
            tool=tool,
            arguments_json=json.dumps(
                canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ),
            request_id=uuid4().hex if request_id is None else request_id,
        )

    def submit(self, prepared):
        if not isinstance(prepared, PreparedTool):
            raise TypeError("submit requires a prepared tool")
        prepared = PreparedTool.model_validate(prepared.model_dump())
        key = prepared.request_id
        try:
            response = self._transport(key, prepared.proposal())
            if not isinstance(response, tuple) or len(response) != 2:
                raise ValueError("invalid response")
            status, body = response
            if (
                type(status) is not int
                or status != 200
                or not isinstance(body, bytes)
                or len(body) > MAX_RESPONSE_BYTES
            ):
                raise ValueError("invalid response")
            return validate_tool_result(
                prepared.tool, StrictToolResult.model_validate_json(body)
            )
        except (OSError, HTTPException, ValueError) as exc:
            raise GatewayCallError(
                key, "Gateway outcome unconfirmed; preserve prepared tool"
            ) from exc
