"""Explicitly provision the local demo without resetting existing records."""

from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.database import create_db_engine, session_factory
from app.models import (
    Actor,
    CorporateContact,
    CorporateResource,
    FinanceBeneficiary,
    Order,
    PolicyVersion,
    Tenant,
)
from app.services.policies import POLICY_ADMIN_ROLE, publish_policy
from app.services.policy_engine import APPROVER_ROLE
from app.services.policy_loader import load_policy
from app.services.postgres import DEMO, Identity

DEMO_SUPPORT_AGENT = Identity(DEMO.tenant_id, UUID(int=107))
DEMO_POLICY_ADMIN = Identity(DEMO.tenant_id, UUID(int=103))
DEMO_APPROVER = Identity(DEMO.tenant_id, UUID(int=104))
DEMO_FINANCE_SUBMITTER = Identity(DEMO.tenant_id, UUID(int=105))
DEMO_FINANCE_CONTROLLER = Identity(DEMO.tenant_id, UUID(int=106))
DEMO_POLICY_PATH = Path(__file__).resolve().parents[1] / "policies" / "shop.yaml"


def main():
    engine = create_db_engine()
    try:
        with session_factory(engine).begin() as db:
            for model, fields in [
                (Tenant, {"name": "shop"}),
                (
                    Actor,
                    {
                        "actor_id": DEMO.actor_id,
                        "name": "sam",
                        "actor_type": "human",
                        "role": "support",
                    },
                ),
                (
                    Actor,
                    {
                        "actor_id": DEMO_POLICY_ADMIN.actor_id,
                        "name": "Demo Policy Administrator",
                        "actor_type": "human",
                        "role": POLICY_ADMIN_ROLE,
                    },
                ),
                (
                    Actor,
                    {
                        "actor_id": DEMO_APPROVER.actor_id,
                        "name": "Demo Refund Approver",
                        "actor_type": "human",
                        "role": APPROVER_ROLE,
                    },
                ),
                (
                    Actor,
                    {
                        "actor_id": DEMO_SUPPORT_AGENT.actor_id,
                        "name": "Demo Support Agent",
                        "actor_type": "agent",
                        "role": "support",
                    },
                ),
                (Order, {"order_id": "A", "paid_amount": 30000, "currency": "AED"}),
                (
                    Actor,
                    {
                        "actor_id": DEMO_FINANCE_SUBMITTER.actor_id,
                        "name": "Demo Finance Submitter",
                        "actor_type": "agent",
                        "role": "finance_submitter",
                    },
                ),
                (
                    Actor,
                    {
                        "actor_id": DEMO_FINANCE_CONTROLLER.actor_id,
                        "name": "Demo Finance Controller",
                        "actor_type": "agent",
                        "role": "finance_controller",
                    },
                ),
                (
                    FinanceBeneficiary,
                    {"payee_id": "DEMO-VENDOR", "name": "Synthetic vendor"},
                ),
                (
                    Order,
                    {
                        "order_id": "DEMO-6F",
                        "paid_amount": 30000,
                        "currency": "AED",
                        "status": "processing",
                        "shipping_address": "Demo address",
                    },
                ),
                (
                    CorporateContact,
                    {
                        "address": "staff@demo.test",
                        "is_internal": True,
                        "role": "support",
                    },
                ),
                (
                    CorporateContact,
                    {"address": "partner@external.test", "is_internal": False},
                ),
                (
                    CorporateResource,
                    {
                        "resource_id": "DEMO-DOC",
                        "kind": "document",
                        "classification": "internal",
                        "allowed_roles": ["support"],
                        "content": {
                            "title": "Synthetic operations memo",
                            "body": "Demo content only.",
                        },
                    },
                ),
                (
                    CorporateResource,
                    {
                        "resource_id": "DEMO-DATA",
                        "kind": "dataset",
                        "classification": "internal",
                        "allowed_roles": ["support"],
                        "content": {
                            "rows": [
                                {
                                    "department": "Operations",
                                    "metric": "Completed tasks",
                                    "value": 42,
                                }
                            ]
                        },
                    },
                ),
            ]:
                db.execute(
                    insert(model)
                    .values(tenant_id=DEMO.tenant_id, **fields)
                    .on_conflict_do_nothing()
                )
            if (
                db.scalar(
                    select(PolicyVersion.policy_version_id)
                    .where(PolicyVersion.tenant_id == DEMO.tenant_id)
                    .limit(1)
                )
                is None
            ):
                publish_policy(db, DEMO_POLICY_ADMIN, load_policy(DEMO_POLICY_PATH))
        print("Demo setup complete. Existing records preserved.")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
