"""Authenticated policy management; no caller-supplied tenant or role."""

from typing import Annotated
from uuid import UUID

import yaml
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes import checked_identity, current_principal
from app.models import PolicyVersion
from app.services.auth import Principal
from app.services.policies import (
    POLICY_ADMIN_ROLE,
    PolicyAuthorizationError,
    PolicyConflictError,
    PolicyNotFoundError,
    PolicyResolutionError,
    latest_policy_row,
    policy_version_row,
    publish_policy,
    require_policy_admin,
    resolve,
    restore_policy,
)
from app.services.policy_loader import MAX_POLICY_BYTES, PolicyError, parse_policy
from app.services.postgres import Identity

router = APIRouter(prefix="/v2/policies", tags=["policies"])
MAX_VERSION = 2**31 - 1
Version = Annotated[int, Field(strict=True, ge=1, le=MAX_VERSION)]


class PolicyDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    yaml: str = Field(min_length=1, max_length=MAX_POLICY_BYTES)


class RestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_version: Version
    new_version: Version


def policy_identity(
    request: Request, who: Annotated[Principal, Depends(current_principal)]
) -> Identity:
    if (
        who.method != "jwt"
        or who.actor_type != "human"
        or who.role != POLICY_ADMIN_ROLE
    ):
        raise HTTPException(403, "Human policy administrator required")
    return checked_identity(request, who)


Admin = Annotated[Identity, Depends(policy_identity)]


def policy_operation(request, identity, operation, *, write=False):
    try:
        with request.app.state.sessions.begin() as db:
            require_policy_admin(db, identity, write=write)
            return operation(db)
    except PolicyAuthorizationError as exc:
        raise HTTPException(403, "Human policy administrator required") from exc
    except PolicyNotFoundError as exc:
        raise HTTPException(404, "Policy version unavailable") from exc
    except PolicyConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except PolicyResolutionError as exc:
        raise HTTPException(409, "Stored policy is invalid") from exc
    except PolicyError as exc:
        raise HTTPException(422, str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Policy operation could not be confirmed") from exc


def metadata(row, active_id: UUID | None):
    return {
        "policy_version_id": row.policy_version_id,
        "version": row.version,
        "created_by": row.created_by,
        "created_at": row.created_at,
        "activated_at": row.activated_at,
        "status": "active"
        if row.policy_version_id == active_id
        else "historical"
        if row.activated_at
        else "inactive",
    }


def detail(row, active_id):
    config = resolve(row).config.model_dump()
    return metadata(row, active_id) | {
        "configuration": config,
        "yaml": yaml.safe_dump(config, sort_keys=False),
    }


@router.get("/active")
def active_policy(request: Request, identity: Admin):
    def op(db):
        row = latest_policy_row(db, identity.tenant_id, activated_only=True)
        if row is None:
            raise PolicyNotFoundError("no active policy")
        return detail(row, row.policy_version_id)

    return policy_operation(request, identity, op)


@router.get("")
def history(
    request: Request,
    identity: Admin,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before_version: Annotated[int | None, Query(ge=1, le=MAX_VERSION)] = None,
):
    def op(db):
        active = latest_policy_row(db, identity.tenant_id, activated_only=True)
        query = select(PolicyVersion).where(
            PolicyVersion.tenant_id == identity.tenant_id
        )
        if before_version is not None:
            query = query.where(PolicyVersion.version < before_version)
        rows = db.scalars(
            query.order_by(PolicyVersion.version.desc()).limit(limit + 1)
        ).all()
        return {
            "items": [
                metadata(row, active.policy_version_id if active else None)
                for row in rows[:limit]
            ],
            "next_before_version": rows[limit - 1].version
            if len(rows) > limit
            else None,
        }

    return policy_operation(request, identity, op)


@router.get("/versions/{version}")
def version_detail(
    request: Request,
    identity: Admin,
    version: Annotated[int, Path(ge=1, le=MAX_VERSION)],
):
    def op(db):
        row = policy_version_row(db, identity.tenant_id, version)
        active = latest_policy_row(db, identity.tenant_id, activated_only=True)
        return detail(row, active.policy_version_id if active else None)

    return policy_operation(request, identity, op)


@router.post("/validate")
def validate_policy(request: Request, identity: Admin, body: PolicyDocument):
    def op(db):
        config = parse_policy(body.yaml)
        latest = latest_policy_row(db, identity.tenant_id)
        expected = latest.version + 1 if latest else 1
        retry = bool(
            latest
            and latest.activated_at
            and latest.version == config.version
            and latest.configuration == config.model_dump()
        )
        return {
            "valid": True,
            "configuration": config.model_dump(),
            "next_version": expected,
            "publishable": config.version == expected or retry,
        }

    return policy_operation(request, identity, op)


@router.post("/publish")
def publish(request: Request, identity: Admin, body: PolicyDocument):
    def op(db):
        result = publish_policy(db, identity, parse_policy(body.yaml))
        return detail(
            policy_version_row(db, identity.tenant_id, result.config.version),
            result.policy_version_id,
        )

    return policy_operation(request, identity, op, write=True)


@router.post("/restore")
def restore(request: Request, identity: Admin, body: RestoreRequest):
    def op(db):
        result = restore_policy(db, identity, body.source_version, body.new_version)
        return detail(
            policy_version_row(db, identity.tenant_id, result.config.version),
            result.policy_version_id,
        )

    return policy_operation(request, identity, op, write=True)
