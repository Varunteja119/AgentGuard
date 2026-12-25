from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, SecretStr
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.schemas.actions import REQUEST_ID_PATTERN, Action, Result, ToolResult
from app.schemas.tools import ToolProposal
from app.serve import expected_heads
from app.services.auth import AuthError, Principal, authenticate, login
from app.services.database_traces import TraceStorageError
from app.services.postgres import Identity
from app.services.tool_registry import available_tools

router = APIRouter()
bearer = HTTPBearer(auto_error=False)


def unauthorized():
    return HTTPException(
        401, "Invalid or missing credentials", headers={"WWW-Authenticate": "Bearer"}
    )


def current_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
):
    state = request.app.state
    if not state.auth_required:
        return Principal(state.identity, "test", "test", "test")
    if (
        credentials is None
        or len(credentials.credentials) > 4096
        or len(request.headers.getlist("authorization")) != 1
    ):
        raise unauthorized()
    try:
        with state.sessions() as db:
            return authenticate(db, credentials.credentials, state.jwt_secret)
    except AuthError as exc:
        raise unauthorized() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Authentication unavailable") from exc


def checked_identity(request, principal):
    identity = principal.identity
    tenant = request.headers.get("X-AgentGuard-Tenant")
    actor = request.headers.get("X-AgentGuard-Actor")
    if (tenant is not None or actor is not None) and (
        tenant != str(identity.tenant_id)
        or actor != str(identity.actor_id)
        or len(request.headers.getlist("X-AgentGuard-Tenant")) != 1
        or len(request.headers.getlist("X-AgentGuard-Actor")) != 1
    ):
        raise HTTPException(409, "Trusted host identity mismatch; no action submitted")
    return identity


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    actor_id: UUID
    password: SecretStr


@router.post("/auth/login")
def human_login(request: Request, body: LoginRequest, response: Response):
    state = request.app.state
    if not state.auth_required:
        raise HTTPException(404, "Authentication unavailable")
    try:
        with state.sessions() as db:
            token = login(
                db,
                Identity(body.tenant_id, body.actor_id),
                body.password.get_secret_value(),
                state.jwt_secret,
            )
    except AuthError as exc:
        raise unauthorized() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Authentication unavailable") from exc
    response.headers["Cache-Control"] = "no-store"
    return {"access_token": token, "token_type": "bearer", "expires_in": 900}


@router.get("/auth/me")
def me(request: Request, who: Annotated[Principal, Depends(current_principal)]):
    if not request.app.state.auth_required:
        raise HTTPException(404, "Authentication unavailable")
    return {
        "tenant_id": who.identity.tenant_id,
        "actor_id": who.identity.actor_id,
        "role": who.role,
        "actor_type": who.actor_type,
        "method": who.method,
    }


@router.get("/health")
def health():
    return {"status": "ok"}


@router.get("/ready", include_in_schema=False)
def ready(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    sessions = getattr(request.app.state, "sessions", None)
    try:
        if sessions is not None:
            with sessions() as db:
                versions = frozenset(
                    db.scalars(text("SELECT version_num FROM alembic_version"))
                )
                if versions == expected_heads():
                    return {"status": "ready"}
    except SQLAlchemyError:
        pass
    response.status_code = 503
    return {"status": "unavailable"}


@router.post("/v1/actions", response_model_exclude_none=True)
def submit_action(
    request: Request,
    action: Action,
    idempotency_key: Annotated[str, Header(pattern=REQUEST_ID_PATTERN)],
    who: Annotated[Principal, Depends(current_principal)],
) -> Result:
    identity = checked_identity(request, who)
    try:
        return request.app.state.evaluate(identity, idempotency_key, action)
    except TraceStorageError as exc:
        raise HTTPException(
            503, "Trace storage error. Action not submitted. Retry with the same key."
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Database error. Retry with the same key.") from exc


@router.get("/v2/tools")
def list_tools(request: Request, who: Annotated[Principal, Depends(current_principal)]):
    checked_identity(request, who)
    return {
        "tools": available_tools()
        if request.app.state.dispatch_tool is not None
        else []
    }


@router.post("/v2/actions", response_model_exclude_none=True)
def submit_tool(
    request: Request,
    proposal: ToolProposal,
    idempotency_key: Annotated[str, Header(pattern=REQUEST_ID_PATTERN)],
    who: Annotated[Principal, Depends(current_principal)],
) -> ToolResult:
    if request.app.state.dispatch_tool is None:
        raise HTTPException(503, "Tool registry requires the modern gateway")
    identity = checked_identity(request, who)
    try:
        result = request.app.state.dispatch_tool(identity, idempotency_key, proposal)
        return ToolResult.model_validate(result.model_dump())
    except TraceStorageError as exc:
        raise HTTPException(
            503, "Trace storage error. Action not submitted. Retry with the same key."
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Database error. Retry with the same key.") from exc
