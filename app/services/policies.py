"""Trusted-host policy publication and tenant-scoped resolution."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select

from app.models import Actor, AuditLog, PolicyVersion, Tenant
from app.schemas.policies import PolicyConfig
from app.services.policy_loader import PolicyError

if TYPE_CHECKING:
    from app.services.postgres import Identity

POLICY_ADMIN_ROLE = "policy_admin"


class PolicyAuthorizationError(PolicyError):
    pass


class PolicyConflictError(PolicyError):
    pass


class PolicyNotFoundError(PolicyError):
    pass


class PolicyResolutionError(PolicyError):
    def __init__(self, message: str, policy_version_id: UUID | None = None):
        super().__init__(message)
        self.policy_version_id = policy_version_id


@dataclass(frozen=True)
class ActivePolicy:
    policy_version_id: UUID
    tenant_id: UUID
    config: PolicyConfig


def resolve(row: PolicyVersion) -> ActivePolicy:
    try:
        config = PolicyConfig.model_validate(row.configuration)
    except ValidationError as exc:
        raise PolicyResolutionError(
            "stored policy is invalid", row.policy_version_id
        ) from exc
    if row.version != config.version:
        raise PolicyResolutionError(
            "stored policy version mismatch", row.policy_version_id
        )
    return ActivePolicy(row.policy_version_id, row.tenant_id, config)


def get_active_policy(db, tenant_id: UUID) -> ActivePolicy:
    """Fail closed; never fall back to an older policy if the latest is invalid."""
    row = latest_policy_row(db, tenant_id, activated_only=True)
    if row is None:
        raise PolicyResolutionError("no active policy for tenant")
    return resolve(row)


def require_policy_admin(db, identity: Identity, *, write=False):
    """Recheck the current actor and serialize tenant-level policy operations."""
    tenant_id, actor_id = identity.tenant_id, identity.actor_id
    tenant = db.get(
        Tenant, tenant_id, with_for_update={"read": not write}, populate_existing=True
    )
    actor = db.get(
        Actor,
        (tenant_id, actor_id),
        with_for_update={"read": True},
        populate_existing=True,
    )
    if (
        tenant is None
        or not tenant.is_active
        or actor is None
        or not actor.is_active
        or actor.actor_type != "human"
        or actor.role != POLICY_ADMIN_ROLE
    ):
        raise PolicyAuthorizationError("policy publication unauthorized")
    return actor


def latest_policy_row(db, tenant_id, *, activated_only=False):
    query = select(PolicyVersion).where(PolicyVersion.tenant_id == tenant_id)
    if activated_only:
        query = query.where(PolicyVersion.activated_at.is_not(None))
    return db.scalar(query.order_by(PolicyVersion.version.desc()).limit(1))


def policy_version_row(db, tenant_id, version):
    row = db.scalar(
        select(PolicyVersion).where(
            PolicyVersion.tenant_id == tenant_id, PolicyVersion.version == version
        )
    )
    if row is None:
        raise PolicyNotFoundError("policy version unavailable")
    return row


def publish_policy(
    db, identity: Identity, policy: PolicyConfig, *, restored_from_version=None
) -> ActivePolicy:
    """Publish and activate together; the caller owns the transaction."""
    tenant_id, actor_id = identity.tenant_id, identity.actor_id
    actor = require_policy_admin(db, identity, write=True)

    # Revalidate even if an in-memory Pydantic model has been modified.
    try:
        config = PolicyConfig.model_validate(
            policy.model_dump(warnings=False)
        ).model_dump()
    except ValidationError as exc:
        raise PolicyError("invalid policy configuration") from exc
    latest = latest_policy_row(db, tenant_id)
    previous = latest.version if latest is not None else 0
    if (
        latest is not None
        and latest.activated_at is not None
        and config["version"] == previous
        and latest.configuration == config
    ):
        return resolve(latest)
    if config["version"] != previous + 1:
        raise PolicyConflictError(f"expected policy version {previous + 1}")

    row = PolicyVersion(
        tenant_id=tenant_id,
        version=config["version"],
        configuration=config,
        created_by=actor_id,
        activated_at=datetime.now(UTC),
    )
    db.add(row)
    db.flush()
    db.add(
        AuditLog(
            tenant_id=tenant_id,
            actor_id=actor_id,
            role_snapshot=actor.role,
            policy_version_id=row.policy_version_id,
            event_type="policy_activated",
            reason="new policy version activated",
            event_metadata={
                "previous_version": previous or None,
                "version": row.version,
                **(
                    {"restored_from_version": restored_from_version}
                    if restored_from_version is not None
                    else {}
                ),
            },
        )
    )
    db.flush()
    return resolve(row)


def restore_policy(
    db, identity: Identity, source_version: int, new_version: int
) -> ActivePolicy:
    """Restore historical contents by publishing a new immutable version."""
    require_policy_admin(db, identity, write=True)
    source = policy_version_row(db, identity.tenant_id, source_version)
    if source.activated_at is None or source_version >= new_version:
        raise PolicyConflictError("restore requires an activated earlier version")
    config = resolve(source).config.model_dump()
    config["version"] = new_version
    latest = latest_policy_row(db, identity.tenant_id)
    if latest is not None and latest.version == new_version:
        # A restoration retry must refer to the original source, not simply
        # match contents that happened to be published independently.
        events = db.scalars(
            select(AuditLog).where(
                AuditLog.tenant_id == identity.tenant_id,
                AuditLog.policy_version_id == latest.policy_version_id,
                AuditLog.event_type == "policy_activated",
            )
        ).all()
        if (
            len(events) != 1
            or events[0].event_metadata.get("restored_from_version") != source_version
        ):
            raise PolicyConflictError(
                "policy version already published by another operation"
            )
    return publish_policy(
        db,
        identity,
        PolicyConfig.model_validate(config),
        restored_from_version=source_version,
    )
