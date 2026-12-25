import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import dotenv_values
from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api.dashboard_routes import router as dashboard_router
from app.api.policy_routes import router as policy_router
from app.api.routes import router
from app.database import ENV_FILE, create_db_engine, session_factory
from app.services.auth import validate_secret
from app.services.database_traces import recorded_submit
from app.services.gateway import evaluate
from app.services.postgres import DEMO
from app.services.tool_registry import dispatch_tool


def create_app(
    db_path: Path | None = None,
    *,
    sessions=None,
    identity=DEMO,
    queued=None,
    auth_required=None,
    jwt_secret=None,
) -> FastAPI:
    # The file-backed legacy demo is test-only. Fixed identities require an
    # explicitly injected session factory; deployed servers cannot opt out.
    secure = db_path is None if auth_required is None else auth_required
    if secure and db_path is not None:
        raise ValueError("legacy SQLite does not support authentication")
    if not secure and db_path is None and sessions is None:
        raise ValueError("authentication bypass requires isolated test sessions")

    @asynccontextmanager
    async def lifespan(api):
        engine = None
        try:
            if db_path is not None:
                api.state.evaluate = lambda who, key, action: evaluate(
                    db_path, key, action
                )
                api.state.dispatch_tool = None
            else:
                if secure:
                    secret = (
                        jwt_secret
                        if jwt_secret is not None
                        else os.getenv("AGENTGUARD_JWT_SECRET")
                        or dotenv_values(ENV_FILE).get("AGENTGUARD_JWT_SECRET")
                    )
                    api.state.jwt_secret = validate_secret(secret)
                if sessions is None:
                    engine = create_db_engine()
                factory = sessions if sessions is not None else session_factory(engine)
                api.state.sessions = factory
                use_queue = (
                    os.getenv("AGENTGUARD_QUEUE_EXECUTION") == "1"
                    if queued is None
                    else queued
                )
                api.state.queued = use_queue
                api.state.evaluate = lambda who, key, action: recorded_submit(
                    factory, who, key, action, queued=use_queue
                )
                api.state.dispatch_tool = lambda who, key, proposal: dispatch_tool(
                    factory, who, key, proposal, queued=use_queue
                )
            yield
        finally:
            if engine is not None:
                engine.dispose()

    api = FastAPI(title="AgentGuard", version="0.3.0", lifespan=lifespan)
    api.state.db_path = db_path
    api.state.identity = identity
    api.state.auth_required = secure
    api.include_router(router)
    api.include_router(policy_router)
    api.include_router(dashboard_router)

    @api.middleware("http")
    async def protect_api_cache(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith(("/auth/", "/v1/", "/v2/")):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @api.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path == "/auth/login":
            return JSONResponse({"detail": "Invalid login request"}, status_code=422)
        if request.url.path.startswith("/v2/policies"):
            return JSONResponse({"detail": "Invalid policy request"}, status_code=422)
        if request.url.path.startswith("/v2/dashboard"):
            return JSONResponse(
                {"detail": "Invalid dashboard request"}, status_code=422
            )
        return await request_validation_exception_handler(request, exc)

    return api


app = create_app()
