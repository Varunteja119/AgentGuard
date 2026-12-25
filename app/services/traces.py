"""Opt-in action traces and offline-only replay of recorded gateway behavior."""

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.agent import RefundAgent
from app.domain_agent import DomainAgent
from app.host_intent import HostIntent
from app.schemas.actions import Result, ToolResult
from app.schemas.catalog import domain_of
from app.sdk import (
    AgentGuardClient,
    GatewayCallError,
    PreparedAction,
    PreparedTool,
    ToolClient,
    validate_tool_result,
)

DEFAULT_TRACE_DIR = Path(__file__).resolve().parents[2] / "agent_traces"
MAX_TRACE_BYTES = 65536


class TraceError(RuntimeError):
    pass


class RecordedResult(Result):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Preparation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: Literal[1] = 1
    trace_id: UUID
    created_at: datetime
    prepared: PreparedAction

    @model_validator(mode="after")
    def refund_only(self):
        if self.prepared.tool != "refund" or self.created_at.utcoffset() is None:
            raise ValueError("invalid trace preparation")
        return self


class Completion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: Literal[1] = 1
    trace_id: UUID
    preparation_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal["gateway_result", "gateway_unconfirmed"]
    result: RecordedResult | None = None

    @model_validator(mode="after")
    def consistent_result(self):
        if (self.status == "gateway_result") != (self.result is not None):
            raise ValueError("inconsistent recorded outcome")
        return self


class ToolPreparation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: Literal[2] = 2
    trace_id: UUID
    created_at: datetime
    prepared: PreparedTool

    @model_validator(mode="after")
    def timezone_required(self):
        if self.created_at.utcoffset() is None:
            raise ValueError("timezone required")
        return self


class RecordedToolResult(ToolResult):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ToolCompletion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: Literal[2] = 2
    trace_id: UUID
    preparation_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal["gateway_result", "gateway_unconfirmed"]
    result: RecordedToolResult | None = None

    @model_validator(mode="after")
    def consistent_result(self):
        if (self.status == "gateway_result") != (self.result is not None):
            raise ValueError("inconsistent recorded outcome")
        return self


def _digest(preparation: Preparation) -> str:
    canonical = json.dumps(
        preparation.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _write_once(path: Path, record: BaseModel):
    data = record.model_dump_json(indent=2).encode("utf-8")
    if len(data) > MAX_TRACE_BYTES:
        raise TraceError("trace record too large")
    try:
        with path.open("xb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
    except OSError as exc:
        raise TraceError("could not persist trace record") from exc


def _read_record(path: Path, model):
    try:
        with path.open("rb") as file:
            data = file.read(MAX_TRACE_BYTES + 1)
        if len(data) > MAX_TRACE_BYTES:
            raise TraceError("trace record too large")
        if model is Preparation or model is Completion:
            version = json.loads(data).get("schema_version")
            if version == 2:
                model = ToolPreparation if model is Preparation else ToolCompletion
        return model.model_validate_json(data)
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        raise TraceError("missing or invalid trace record") from exc


@dataclass(frozen=True)
class TraceHandle:
    path: Path
    preparation: Preparation | ToolPreparation


class TraceStore:
    def __init__(self, root: Path = DEFAULT_TRACE_DIR):
        self.root = root

    def begin(self, prepared: PreparedAction | PreparedTool) -> TraceHandle:
        model = ToolPreparation if isinstance(prepared, PreparedTool) else Preparation
        preparation = model(
            trace_id=uuid4(), created_at=datetime.now(UTC), prepared=prepared
        )
        path = self.root / preparation.trace_id.hex
        try:
            path.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise TraceError("could not create trace directory") from exc
        _write_once(path / "prepared.json", preparation)
        return TraceHandle(path, preparation)

    def export(
        self,
        preparation: Preparation | ToolPreparation,
        completion: Completion | ToolCompletion | None,
    ) -> TraceHandle:
        if completion is not None and (
            completion.trace_id != preparation.trace_id
            or completion.preparation_digest != _digest(preparation)
            or completion.schema_version != preparation.schema_version
        ):
            raise TraceError("trace preparation and outcome do not match")
        path = self.root / preparation.trace_id.hex
        try:
            path.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise TraceError("could not create export directory") from exc
        _write_once(path / "prepared.json", preparation)
        if completion is not None:
            _write_once(path / "outcome.json", completion)
        return TraceHandle(path, preparation)

    def finish(self, handle: TraceHandle, result: Result | None):
        generic = isinstance(handle.preparation, ToolPreparation)
        result_type = RecordedToolResult if generic else RecordedResult
        recorded = (
            result_type.model_validate(result.model_dump())
            if result is not None
            else None
        )
        completion_type = ToolCompletion if generic else Completion
        completion = completion_type(
            trace_id=handle.preparation.trace_id,
            preparation_digest=_digest(handle.preparation),
            status="gateway_result" if recorded is not None else "gateway_unconfirmed",
            result=recorded,
        )
        _write_once(handle.path / "outcome.json", completion)


class RecordingClient(AgentGuardClient):
    """Persist the exact prepared request before submitting it to the gateway."""

    def __init__(self, client: AgentGuardClient, store: TraceStore):
        self.client = client
        self.store = store
        self.last_trace: TraceHandle | None = None
        self.recording_error = False

    def _finish(self, handle, result):
        try:
            self.store.finish(handle, result)
        except (TraceError, ValidationError):
            # Never turn a confirmed gateway outcome into a failed action or retry.
            self.recording_error = True

    def submit(self, prepared: PreparedAction) -> Result:
        self.last_trace = None
        self.recording_error = False
        handle = self.store.begin(PreparedAction.model_validate(prepared.model_dump()))
        self.last_trace = handle
        try:
            result = self.client.submit(prepared)
        except GatewayCallError:
            self._finish(handle, None)
            raise
        self._finish(handle, result)
        return result


class RecordingToolClient(RecordingClient, ToolClient):
    prepare_tool = staticmethod(ToolClient.prepare_tool)

    def submit(self, prepared):
        self.last_trace = None
        self.recording_error = False
        handle = self.store.begin(PreparedTool.model_validate(prepared.model_dump()))
        self.last_trace = handle
        try:
            result = self.client.submit(prepared)
        except GatewayCallError:
            self._finish(handle, None)
            raise
        self._finish(handle, result)
        return result


def load_trace(path: Path):
    preparation = _read_record(path / "prepared.json", Preparation)
    outcome_path = path / "outcome.json"
    if not outcome_path.exists():
        return preparation, None
    completion = _read_record(outcome_path, Completion)
    if (
        completion.trace_id != preparation.trace_id
        or completion.preparation_digest != _digest(preparation)
        or completion.schema_version != preparation.schema_version
    ):
        raise TraceError("trace preparation and outcome do not match")
    return preparation, completion


def replay_trace(path: Path) -> dict:
    """Re-exercise agent/SDK handling with recorded data, never a live transport."""
    preparation, completion = load_trace(path)
    prepared = preparation.prepared
    generic = isinstance(prepared, PreparedTool)
    action = (
        prepared.proposal() if generic else prepared.model_dump(exclude={"request_id"})
    )
    recorded = completion.result if completion is not None else None
    if generic and recorded is not None:
        try:
            validate_tool_result(prepared.tool, recorded)
        except ValueError as exc:
            raise TraceError("invalid recorded tool result") from exc
    calls = []

    def model(messages, tools):
        return {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": prepared.tool,
                                    "arguments": json.dumps(
                                        prepared.arguments
                                        if generic
                                        else {
                                            "order": prepared.order,
                                            "amount": prepared.amount,
                                        }
                                    ),
                                },
                            }
                        ],
                    },
                }
            ]
        }

    def offline_transport(key, payload):
        calls.append((key, payload))
        if recorded is None:
            raise TimeoutError("offline replay of unconfirmed outcome")
        return 200, recorded.model_dump_json().encode("utf-8")

    agent = (
        DomainAgent(domain_of(prepared.tool), model, ToolClient(offline_transport))
        if generic
        else RefundAgent(model, AgentGuardClient(offline_transport))
    )
    outcome = agent.run(
        "Replay recorded synthetic action",
        request_id=prepared.request_id,
        intent=HostIntent.exact(
            prepared.tool if generic else "issue_refund",
            prepared.arguments
            if generic
            else {"order": prepared.order, "amount": prepared.amount},
            request_id=prepared.request_id,
        ),
    )
    expected = "gateway_result" if recorded is not None else "gateway_unconfirmed"
    matched = (
        outcome.status == expected
        and outcome.prepared == prepared
        and calls == [(prepared.request_id, action)]
        and (outcome.result.model_dump() if outcome.result else None)
        == (recorded.model_dump() if recorded else None)
    )
    return {
        "trace_id": str(preparation.trace_id),
        "recorded_status": completion.status if completion else "incomplete",
        "recorded_decision": recorded.decision if recorded else None,
        "replayed_status": outcome.status,
        "matched": matched,
        "historical_result_confirmed": recorded is not None,
        "mode": "offline_recorded_response",
    }
