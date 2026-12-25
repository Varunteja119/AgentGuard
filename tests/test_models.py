from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import create_engine, insert
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateTable

from app.models import (
    ActionLedger,
    Actor,
    Approval,
    AuditLog,
    Base,
    Order,
    PolicyVersion,
    Refund,
    Tenant,
)

SHOP, OTHER, SAM, PRIYA, ALI, POLICY = [UUID(int=i) for i in range(1, 7)]
NOW = datetime.now(UTC)
LATER = NOW + timedelta(hours=1)


def test_postgres_schema():
    Base.registry.configure()
    tables = Base.metadata.sorted_tables
    assert len(tables) == 19
    ddl = " ".join(
        str(CreateTable(t).compile(dialect=postgresql.dialect())) for t in tables
    )
    assert "JSONB" in ddl and "TIMESTAMP WITH TIME ZONE" in ddl


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        Base.metadata.create_all(conn)
        for tenant, actor in [(SHOP, SAM), (OTHER, ALI), (SHOP, PRIYA)]:
            if actor != PRIYA:
                conn.execute(insert(Tenant).values(tenant_id=tenant, name="Store"))
                conn.execute(
                    insert(Order).values(
                        tenant_id=tenant,
                        order_id="A",
                        paid_amount=30000,
                        currency="AED",
                    )
                )
            conn.execute(
                insert(Actor).values(
                    tenant_id=tenant,
                    actor_id=actor,
                    name="Staff",
                    actor_type="human",
                    role="manager",
                )
            )
            if actor != PRIYA:
                for key, decision in [("one", "allow"), ("two", "review")]:
                    conn.execute(
                        insert(ActionLedger).values(
                            tenant_id=tenant,
                            request_id=key,
                            actor_id=actor,
                            tool_name="refund",
                            payload={},
                            payload_hash="example",
                            decision=decision,
                            reason="test",
                        )
                    )
        conn.execute(
            insert(PolicyVersion).values(
                tenant_id=OTHER,
                policy_version_id=POLICY,
                configuration={},
                created_by=ALI,
                version=1,
            )
        )
        yield conn
    engine.dispose()


def test_duplicate_refund(db):
    row = insert(Refund).values(
        tenant_id=SHOP, order_id="A", request_id="one", amount=100
    )
    db.execute(row)
    with pytest.raises(IntegrityError):
        db.execute(row)


@pytest.mark.parametrize(
    "changes",
    [
        {"reviewed_by": SAM},
        {"reviewed_by": ALI},
        {"requested_by": PRIYA, "reviewed_by": SAM},
        {"reviewed_at": LATER},
        {"reviewed_by": None},
    ],
)
def test_invalid_review(db, changes):
    fields = {
        "tenant_id": SHOP,
        "request_id": "two",
        "requested_by": SAM,
        "reviewed_by": PRIYA,
        "status": "approved",
        "created_at": NOW,
        "reviewed_at": NOW,
        "expires_at": LATER,
    }
    with pytest.raises(IntegrityError):
        db.execute(insert(Approval).values(fields | changes))
    db.execute(insert(Approval).values(fields))


def test_cross_tenant_policy(db):
    with pytest.raises(IntegrityError):
        db.execute(
            insert(AuditLog).values(
                tenant_id=SHOP,
                actor_id=SAM,
                role_snapshot="manager",
                event_type="review",
                reason="test",
                policy_version_id=POLICY,
            )
        )


def test_cross_tenant_order(db):
    db.execute(
        insert(Order).values(
            tenant_id=OTHER, order_id="B", paid_amount=100, currency="AED"
        )
    )
    with pytest.raises(IntegrityError):
        db.execute(
            insert(Refund).values(
                tenant_id=SHOP, order_id="B", request_id="one", amount=50
            )
        )
