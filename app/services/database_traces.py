"""Durable gateway-side trace preparation, finalization and scoped JSON export."""

import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.models import ActionLedger, Actor, AgentTrace, Tenant
from app.schemas.actions import Action, Result, ToolCommand
from app.schemas.catalog import public_proposal
from app.sdk import PreparedAction, ToolClient, validate_tool_result
from app.services.handlers import LOCAL_HANDLERS
from app.services.policies import PolicyResolutionError, get_active_policy
from app.services.policy_engine import ActorContext
from app.services.postgres import (
    REFUND_HANDLER,
    Identity,
    payload_digest,
    submit_action,
)
from app.services.traces import (
    Completion,
    Preparation,
    RecordedResult,
    RecordedToolResult,
    ToolCompletion,
    ToolPreparation,
    TraceError,
    TraceStore,
    _digest,
)


class TraceStorageError(RuntimeError):
    pass


def begin_trace(
    sessions, identity: Identity, request_id: str, action: ToolCommand, *, protocol="v1"
) -> UUID | None:
    if protocol == "v1":
        if action.tool != "refund":
            return None
        prepared = PreparedAction.model_validate(
            {**action.model_dump(), "request_id": request_id}
        )
        payload = prepared.model_dump(exclude={"request_id"})
    else:
        payload = action.model_dump()
        tool, args = public_proposal(payload)
        ToolClient.prepare_tool(tool, args, request_id=request_id)
    trace_id = uuid4()
    with sessions.begin() as db:
        if db.get(Actor, (identity.tenant_id, identity.actor_id)) is None:
            return None  # Let the gateway deny the unavailable identity normally.
        db.add(
            AgentTrace(
                tenant_id=identity.tenant_id,
                actor_id=identity.actor_id,
                trace_id=trace_id,
                request_id=request_id,
                payload=payload,
                payload_hash=payload_digest(payload),
                protocol=protocol,
                status="prepared",
                created_at=datetime.now(UTC),
            )
        )
    return trace_id


def finish_trace(sessions, identity: Identity, trace_id: UUID, result: Result | None):
    with sessions.begin() as db:
        row = db.get(AgentTrace, (identity.tenant_id, trace_id), with_for_update=True)
        if row is None or row.actor_id != identity.actor_id or row.status != "prepared":
            raise TraceStorageError("trace unavailable or already completed")
        if payload_digest(row.payload) != row.payload_hash:
            raise TraceStorageError("trace payload mismatch")
        ledger = db.get(ActionLedger, (identity.tenant_id, row.request_id))
        # A same-key conflict must never link to a different actor or different action.
        if ledger is not None and (
            ledger.actor_id == row.actor_id
            and ledger.payload == row.payload
            and ledger.payload_hash == row.payload_hash
        ):
            row.ledger_request_id = row.request_id
        row.status = "gateway_result" if result is not None else "gateway_unconfirmed"
        row.result = (
            result.model_dump(
                mode="json", exclude={"trace_id", "trace_recording_status"}
            )
            if result
            else None
        )
        row.completed_at = datetime.now(UTC)


def recorded_submit(
    sessions, identity: Identity, request_id: str, action: Action, *, queued=False
) -> Result:
    return recorded_command_submit(
        sessions,
        identity,
        request_id,
        action,
        submit_action,
        queued=queued,
        protocol="v1",
    )


def recorded_command_submit(
    sessions, identity, request_id, action, submit, *, queued=False, protocol="v2"
):
    try:
        trace_id = begin_trace(
            sessions, identity, request_id, action, protocol=protocol
        )
    except (SQLAlchemyError, ValueError) as exc:
        raise TraceStorageError(
            "trace preparation failed; action not submitted"
        ) from exc
    try:
        result = submit(sessions, identity, request_id, action, queued=queued)
    except SQLAlchemyError:
        if trace_id is not None:
            try:
                finish_trace(sessions, identity, trace_id, None)
            except (SQLAlchemyError, TraceStorageError):
                pass  # The committed prepared trace remains unconfirmed.
        raise
    if trace_id is None:
        return result
    result.trace_id = trace_id
    try:
        finish_trace(sessions, identity, trace_id, result)
    except (SQLAlchemyError, TraceStorageError):
        result.trace_recording_status = "incomplete"
    else:
        result.trace_recording_status = "recorded"
    return result


def export_trace(sessions, identity: Identity, trace_id: UUID, store: TraceStore):
    """Original active actor only, within the host-authorized tenant."""
    with sessions.begin() as db:
        actor = db.get(
            Actor,
            (identity.tenant_id, identity.actor_id),
            with_for_update={"read": True},
        )
        tenant = db.get(Tenant, identity.tenant_id, with_for_update={"read": True})
        row = db.get(AgentTrace, (identity.tenant_id, trace_id))
        if (
            actor is None
            or tenant is None
            or not actor.is_active
            or not tenant.is_active
            or row is None
            or row.actor_id != identity.actor_id
        ):
            raise TraceStorageError("trace unavailable")
        if payload_digest(row.payload) != row.payload_hash:
            raise TraceStorageError("trace payload mismatch")
        try:
            created_at = row.created_at
            # SQLite's test dialect returns a naive timestamp from a UTC value.
            if created_at.utcoffset() is None:
                created_at = created_at.replace(tzinfo=UTC)
            generic = row.protocol == "v2"
            if generic:
                tool, args = public_proposal(row.payload)
                command = ToolClient.prepare_tool(tool, args, request_id=row.request_id)
            else:
                command = PreparedAction.model_validate(
                    {**row.payload, "request_id": row.request_id}
                )
            preparation_type = ToolPreparation if generic else Preparation
            result_type = RecordedToolResult if generic else RecordedResult
            completion_type = ToolCompletion if generic else Completion
            prepared = preparation_type(
                trace_id=row.trace_id,
                created_at=created_at,
                prepared=command,
            )
            completion = None
            if row.status != "prepared":
                recorded = (
                    result_type.model_validate_json(json.dumps(row.result))
                    if row.result is not None
                    else None
                )
                if generic and recorded is not None:
                    validate_tool_result(tool, recorded)
                    if recorded.data is not None:
                        # Historical sensitive data cannot bypass current permissions.
                        handler = (
                            REFUND_HANDLER
                            if tool == "issue_refund"
                            else LOCAL_HANDLERS[tool]
                        )
                        active = get_active_policy(db, identity.tenant_id)
                        snapshot = handler.load_prior(
                            db, identity.tenant_id, row.request_id
                        )
                        if (
                            not handler.role_allowed(actor.role, active.config)
                            or row.ledger_request_id != row.request_id
                            or snapshot.ledger is None
                            or snapshot.ledger.actor_id != identity.actor_id
                            or snapshot.ledger.payload != row.payload
                        ):
                            raise TraceStorageError("trace data access unavailable")
                        check = getattr(handler, "replay_denial", None)
                        if check and check(
                            db,
                            ActorContext(
                                identity.tenant_id,
                                actor.role,
                                True,
                                True,
                                actor.actor_id,
                            ),
                            active,
                            handler.command_type.model_validate(row.payload),
                            snapshot,
                            recorded,
                        ):
                            raise TraceStorageError("trace data access unavailable")
                completion = completion_type(
                    trace_id=row.trace_id,
                    preparation_digest=_digest(prepared),
                    status=row.status,
                    result=recorded,
                )
        except (ValidationError, TypeError, ValueError, PolicyResolutionError) as exc:
            raise TraceStorageError("invalid stored trace") from exc
    try:
        return store.export(prepared, completion)
    except TraceError as exc:
        raise TraceStorageError("could not export trace") from exc
