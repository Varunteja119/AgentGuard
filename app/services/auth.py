"""Store only credential digests; bind credentials to existing scoped actors."""

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import jwt
from sqlalchemy import and_, select

from app.models import Actor, ApiCredential, PasswordCredential, Tenant
from app.services.postgres import Identity

ISSUER = "agentguard"
AUDIENCE = "agentguard-api"
TOKEN_LIFETIME = timedelta(minutes=15)
KEY_LIFETIME = timedelta(days=90)
KEY_PATTERN = re.compile(r"agk_[A-Za-z0-9_-]{43}")


class AuthError(ValueError):
    pass


@dataclass(frozen=True)
class Principal:
    identity: Identity
    role: str
    actor_type: str
    method: str


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def active_actor(db, identity):
    actor = db.get(Actor, (identity.tenant_id, identity.actor_id))
    tenant = db.get(Tenant, identity.tenant_id)
    if not actor or not tenant or not actor.is_active or not tenant.is_active:
        raise AuthError("invalid credentials")
    return actor


def principal(actor, method):
    return Principal(
        Identity(actor.tenant_id, actor.actor_id), actor.role, actor.actor_type, method
    )


def issue_api_key(db, identity):
    actor = active_actor(db, identity)
    if actor.actor_type not in ("agent", "service"):
        raise AuthError("API keys require an agent or service actor")
    key = "agk_" + secrets.token_urlsafe(32)
    db.add(
        ApiCredential(
            key_hash=digest(key),
            tenant_id=identity.tenant_id,
            actor_id=identity.actor_id,
            expires_at=datetime.now(UTC) + KEY_LIFETIME,
        )
    )
    return key


def revoke_api_key(db, identity, key_hash):
    credential = db.get(ApiCredential, key_hash, with_for_update=True)
    if not credential or (credential.tenant_id, credential.actor_id) != (
        identity.tenant_id,
        identity.actor_id,
    ):
        raise AuthError("credential unavailable")
    credential.revoked_at = datetime.now(UTC)


def _derive(password, salt):
    return hashlib.scrypt(
        password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024
    ).hex()


def set_password(db, identity, password):
    if active_actor(db, identity).actor_type != "human":
        raise AuthError("passwords require a human actor")
    if not 12 <= len(password) <= 256:
        raise AuthError("password must contain 12–256 characters")
    salt = secrets.token_bytes(16)
    value = salt.hex() + ":" + _derive(password, salt)
    credential = db.get(
        PasswordCredential,
        (identity.tenant_id, identity.actor_id),
        with_for_update=True,
    )
    if credential is None:
        db.add(
            PasswordCredential(
                tenant_id=identity.tenant_id,
                actor_id=identity.actor_id,
                password_hash=value,
            )
        )
    else:
        credential.password_hash = value
        credential.version = uuid4()


def _check_password(password, stored):
    if not 1 <= len(password) <= 256:
        return False
    salt, expected = stored.split(":") if stored else ("00" * 16, "00" * 64)
    return (
        hmac.compare_digest(_derive(password, bytes.fromhex(salt)), expected)
        and stored is not None
    )


def validate_secret(secret):
    if not isinstance(secret, str) or len(secret.encode()) < 32:
        raise ValueError("AGENTGUARD_JWT_SECRET must contain at least 32 bytes")
    return secret


def login(db, identity, password, secret):
    credential = db.get(PasswordCredential, (identity.tenant_id, identity.actor_id))
    if not _check_password(password, credential.password_hash if credential else None):
        raise AuthError("invalid credentials")
    actor = active_actor(db, identity)
    if actor.actor_type != "human":
        raise AuthError("invalid credentials")
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": str(identity.actor_id),
            "tenant": str(identity.tenant_id),
            "ver": str(credential.version),
            "iat": now,
            "exp": now + TOKEN_LIFETIME,
        },
        secret,
        algorithm="HS256",
    )


def authenticate(db, token, secret):
    if KEY_PATTERN.fullmatch(token):
        actor = db.scalar(
            select(Actor)
            .join(Tenant, Tenant.tenant_id == Actor.tenant_id)
            .join(
                ApiCredential,
                and_(
                    ApiCredential.tenant_id == Actor.tenant_id,
                    ApiCredential.actor_id == Actor.actor_id,
                ),
            )
            .where(
                ApiCredential.key_hash == digest(token),
                ApiCredential.revoked_at.is_(None),
                ApiCredential.expires_at > datetime.now(UTC),
                Tenant.is_active.is_(True),
                Actor.is_active.is_(True),
                Actor.actor_type.in_(("agent", "service")),
            )
        )
        if actor is None:
            raise AuthError("invalid credentials")
        return principal(actor, "api_key")
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            issuer=ISSUER,
            audience=AUDIENCE,
            options={"require": ["iss", "aud", "sub", "tenant", "ver", "iat", "exp"]},
        )
        identity = Identity(UUID(claims["tenant"]), UUID(claims["sub"]))
        version = UUID(claims["ver"])
    except (jwt.InvalidTokenError, ValueError, TypeError, AttributeError) as exc:
        raise AuthError("invalid credentials") from exc
    actor = db.scalar(
        select(Actor)
        .join(Tenant, Tenant.tenant_id == Actor.tenant_id)
        .join(
            PasswordCredential,
            and_(
                PasswordCredential.tenant_id == Actor.tenant_id,
                PasswordCredential.actor_id == Actor.actor_id,
            ),
        )
        .where(
            Actor.tenant_id == identity.tenant_id,
            Actor.actor_id == identity.actor_id,
            PasswordCredential.version == version,
            Tenant.is_active.is_(True),
            Actor.is_active.is_(True),
            Actor.actor_type == "human",
        )
    )
    if actor is None:
        raise AuthError("invalid credentials")
    return principal(actor, "jwt")
