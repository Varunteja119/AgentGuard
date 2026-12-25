from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app.models import Actor, AuditLog, Base, PolicyVersion, Tenant
from app.schemas.policies import PolicyConfig
from app.services.policies import get_active_policy, publish_policy
from app.services.policy_loader import PolicyError
from app.services.postgres import Identity

SHOP, OTHER = [Identity(uuid4(), uuid4()) for _ in range(2)]
SUPPORT, AGENT = [Identity(SHOP.tenant_id, uuid4()) for _ in range(2)]


def policy(version=1, limit=10000):
    return PolicyConfig.model_validate(
        {
            "version": version,
            "currency": "AED",
            "refund": {
                "allowed_roles": ["support"],
                "automatic_cumulative_limit": limit,
                "require_approval_above_limit": True,
            },
        }
    )


@pytest.fixture
def sessions():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        Base.metadata.create_all(conn)
    factory = sessionmaker(engine)
    try:
        with factory.begin() as db:
            for who in (SHOP, OTHER):
                db.add(Tenant(tenant_id=who.tenant_id, name="Test"))
            db.flush()
            for who, role, kind in [
                (SHOP, "policy_admin", "human"),
                (OTHER, "policy_admin", "human"),
                (SUPPORT, "support", "human"),
                (AGENT, "policy_admin", "agent"),
            ]:
                db.add(
                    Actor(
                        tenant_id=who.tenant_id,
                        actor_id=who.actor_id,
                        name="Test",
                        role=role,
                        actor_type=kind,
                    )
                )
        yield factory
    finally:
        engine.dispose()


def test_tenant_policy_versions(sessions):
    with sessions.begin() as db:
        first = publish_policy(db, SHOP, policy())
        assert (
            publish_policy(db, SHOP, policy()).policy_version_id
            == first.policy_version_id
        )
        second = publish_policy(db, SHOP, policy(2, 5000))
        other = publish_policy(db, OTHER, policy(1, 2500))
        assert get_active_policy(db, SHOP.tenant_id) == second
        assert get_active_policy(db, OTHER.tenant_id) == other
        assert (
            db.get(PolicyVersion, first.policy_version_id).configuration
            == policy().model_dump()
        )
        assert len(db.scalars(select(PolicyVersion)).all()) == 3
        events = db.scalars(select(AuditLog)).all()
        assert len(events) == 3
        assert {e.policy_version_id for e in events} == {
            first.policy_version_id,
            second.policy_version_id,
            other.policy_version_id,
        }
        assert all(e.event_type == "policy_activated" for e in events)


def test_version_conflicts(sessions):
    with sessions.begin() as db:
        with pytest.raises(PolicyError, match="expected policy version 1"):
            publish_policy(db, SHOP, policy(2))
        publish_policy(db, SHOP, policy())
        with pytest.raises(PolicyError, match="expected policy version 2"):
            publish_policy(db, SHOP, policy(1, 1))
        publish_policy(db, SHOP, policy(2))
        with pytest.raises(PolicyError, match="expected policy version 3"):
            publish_policy(db, SHOP, policy(1))


@pytest.mark.parametrize(
    "who", [SUPPORT, AGENT, Identity(OTHER.tenant_id, SHOP.actor_id)]
)
def test_unauthorized_publication(sessions, who):
    with sessions.begin() as db:
        with pytest.raises(PolicyError, match="unauthorized"):
            publish_policy(db, who, policy())
        assert db.scalar(select(PolicyVersion)) is None


@pytest.mark.parametrize("inactive", ["tenant", "actor"])
def test_inactive_publication(sessions, inactive):
    with sessions.begin() as db:
        account = (
            db.get(Tenant, SHOP.tenant_id)
            if inactive == "tenant"
            else db.get(Actor, (SHOP.tenant_id, SHOP.actor_id))
        )
        account.is_active = False
        db.flush()
        with pytest.raises(PolicyError, match="unauthorized"):
            publish_policy(db, SHOP, policy())


def test_missing_policy(sessions):
    with sessions.begin() as db:
        publish_policy(db, SHOP, policy())
        with pytest.raises(PolicyError, match="no active policy"):
            get_active_policy(db, OTHER.tenant_id)


@pytest.mark.parametrize("configuration", [{}, policy().model_dump()])
def test_corrupt_latest_policy_fails_closed(sessions, configuration):
    with sessions.begin() as db:
        publish_policy(db, SHOP, policy())
        db.add(
            PolicyVersion(
                tenant_id=SHOP.tenant_id,
                created_by=SHOP.actor_id,
                version=2,
                configuration=configuration,
                activated_at=datetime.now(UTC),
            )
        )
        db.flush()
        with pytest.raises(PolicyError, match="stored policy"):
            get_active_policy(db, SHOP.tenant_id)


def test_audit_failure_rolls_back_publication(sessions):
    def fail(*args):
        raise RuntimeError("audit unavailable")

    event.listen(AuditLog, "before_insert", fail)
    try:
        with (
            pytest.raises(RuntimeError, match="audit unavailable"),
            sessions.begin() as db,
        ):
            publish_policy(db, SHOP, policy())
    finally:
        event.remove(AuditLog, "before_insert", fail)
    with sessions.begin() as db:
        assert db.scalar(select(PolicyVersion)) is None
        assert db.scalar(select(AuditLog)) is None
