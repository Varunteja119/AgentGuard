import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from test_gateway import policy_config, setup_shop

from app.database import create_db_engine
from app.main import create_app
from app.models import (
    ActionLedger,
    Actor,
    AuditLog,
    Base,
    CommunicationDelivery,
    CorporateContact,
    CorporateResource,
    ToolReceipt,
)
from app.schemas.policies import PolicyConfig
from app.schemas.tools import ToolProposal
from app.services.approvals import (
    ApprovalError,
    approve_approval,
    list_pending_approvals,
    reject_approval,
)
from app.services.policies import publish_policy
from app.services.tool_registry import dispatch_tool

INTERNAL = "staff@demo.test"
EXTERNAL = "partner@external.test"
WRONG_ROLE = "guest@demo.test"
EMAIL = {"subject": "Synthetic update", "body": "Test only"}


@pytest.fixture
def sessions():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        Base.metadata.create_all(conn)
    try:
        yield sessionmaker(engine)
    finally:
        engine.dispose()


def config(version=2, *, review=False):
    return PolicyConfig.model_validate(
        policy_config(version).model_dump()
        | {
            "tools": {
                name: {"allowed_roles": ["support"], "require_approval": review}
                for name in (
                    "send_email",
                    "read_document",
                    "share_document",
                    "export_data",
                )
            }
        }
    )


def setup(factory):
    support, reviewer, guest, admin = setup_shop(factory)
    tenant = support.tenant_id
    with factory.begin() as db:
        db.get(Actor, (tenant, reviewer.actor_id)).role = "approver"
        db.add_all(
            [
                CorporateContact(
                    tenant_id=tenant, address=INTERNAL, is_internal=True, role="support"
                ),
                CorporateContact(tenant_id=tenant, address=EXTERNAL, is_internal=False),
                CorporateContact(
                    tenant_id=tenant, address=WRONG_ROLE, is_internal=True, role="guest"
                ),
                CorporateContact(
                    tenant_id=tenant,
                    address="disabled@demo.test",
                    is_internal=True,
                    role="support",
                    is_active=False,
                ),
            ]
        )
        for name, kind, classification, roles in [
            ("doc", "document", "internal", ["support"]),
            ("restricted", "document", "restricted", ["support"]),
            ("private", "document", "internal", ["manager"]),
            ("data", "dataset", "internal", ["support"]),
            ("private-data", "dataset", "restricted", ["support"]),
        ]:
            content = (
                {"title": "Demo memo", "body": "Synthetic information"}
                if kind == "document"
                else {"rows": [{"department": "Ops", "metric": "Tasks", "value": 12}]}
            )
            db.add(
                CorporateResource(
                    tenant_id=tenant,
                    resource_id=name,
                    kind=kind,
                    classification=classification,
                    allowed_roles=roles,
                    content=content,
                )
            )
        publish_policy(db, admin, config())
    return support, reviewer, guest, admin


def call(factory, identity, key, tool, /, **args):
    return dispatch_tool(
        factory, identity, key, ToolProposal(tool=tool, arguments=args), queued=True
    )


def review(factory, reviewer, result):
    pending = next(
        item
        for item in list_pending_approvals(factory, reviewer)
        if item.approval_id == result.approval_id
    )
    return approve_approval(
        factory,
        reviewer,
        result.approval_id,
        expected_payload_hash=pending.payload_hash,
        queued=True,
    )


def exercise(factory):
    actor, reviewer, guest, _ = setup(factory)
    foreign, foreign_reviewer, _, _ = setup(factory)
    tenant = actor.tenant_id
    with factory.begin() as db:
        db.add(
            CorporateResource(
                tenant_id=foreign.tenant_id,
                resource_id="foreign",
                kind="document",
                classification="internal",
                allowed_roles=["support"],
                content={"title": "Foreign", "body": "Never disclose"},
            )
        )
        db.add(
            CorporateContact(
                tenant_id=foreign.tenant_id,
                address="foreign@demo.test",
                is_internal=True,
                role="support",
            )
        )
    read = call(factory, actor, "read", "read_document", document="doc")
    assert read.decision == "allow" and read.data["body"] == "Synthetic information"
    assert (
        call(factory, actor, "read", "read_document", document="doc").data == read.data
    )
    assert (
        call(factory, actor, "foreign", "read_document", document="foreign").reason
        == "resource unavailable"
    )
    assert (
        call(factory, actor, "private", "read_document", document="private").reason
        == "resource unavailable"
    )
    assert (
        call(factory, guest, "guest", "read_document", document="doc").decision
        == "deny"
    )
    assert call(
        factory, actor, "internal", "send_email", recipient=INTERNAL, **EMAIL
    ).data == {"recipient": INTERNAL, "status": "recorded_locally"}
    assert (
        call(
            factory, actor, "internal", "send_email", recipient=INTERNAL, **EMAIL
        ).decision
        == "replay"
    )
    assert (
        call(
            factory,
            actor,
            "foreign-mail",
            "send_email",
            recipient="foreign@demo.test",
            **EMAIL,
        ).reason
        == "recipient unavailable"
    )
    external = call(
        factory, actor, "external", "send_email", recipient=EXTERNAL, **EMAIL
    )
    share = call(
        factory,
        actor,
        "share",
        "share_document",
        document="doc",
        expected_version=1,
        recipient=INTERNAL,
    )
    export = call(
        factory, actor, "export", "export_data", dataset="data", expected_version=1
    )
    assert {result.decision for result in (external, share, export)} == {"review"}
    assert all(
        getattr(result, "data", None) is None for result in (external, share, export)
    )
    with factory.begin() as db:
        assert db.get(CommunicationDelivery, (tenant, "external")) is None
        assert db.get(ToolReceipt, (tenant, "export")) is None
    with pytest.raises(ApprovalError):
        approve_approval(
            factory, foreign_reviewer, share.approval_id, expected_payload_hash="wrong"
        )
    with pytest.raises(ApprovalError):
        approve_approval(
            factory, actor, share.approval_id, expected_payload_hash="wrong"
        )
    for result in (external, share, export):
        assert review(factory, reviewer, result).execution_status == "succeeded"
    assert (
        call(
            factory,
            actor,
            "share",
            "share_document",
            document="doc",
            expected_version=1,
            recipient=INTERNAL,
        ).data["status"]
        == "shared_locally"
    )
    assert (
        call(
            factory,
            actor,
            "share2",
            "share_document",
            document="doc",
            expected_version=1,
            recipient=INTERNAL,
        ).reason
        == "document version already shared"
    )
    assert (
        call(
            factory, actor, "export", "export_data", dataset="data", expected_version=1
        ).data["rows"][0]["value"]
        == 12
    )
    with factory.begin() as db:
        assert (
            len(
                db.scalars(
                    select(CommunicationDelivery).where(
                        CommunicationDelivery.tenant_id == tenant
                    )
                ).all()
            )
            == 3
        )
        assert db.get(ActionLedger, (tenant, "export")).execution_status == "succeeded"
        assert (
            db.scalar(
                select(AuditLog).where(
                    AuditLog.tenant_id == tenant,
                    AuditLog.request_id == "export",
                    AuditLog.event_type == "approval_executed",
                )
            )
            is not None
        )
        db.get(CorporateResource, (tenant, "data")).classification = "restricted"
        db.get(CorporateResource, (tenant, "doc")).allowed_roles = ["manager"]
    assert (
        call(factory, actor, "read", "read_document", document="doc").decision == "deny"
    )
    assert (
        call(
            factory, actor, "export", "export_data", dataset="data", expected_version=1
        ).reason
        == "restricted resource"
    )


def test_communication_workflow(sessions):
    exercise(sessions)


@pytest.mark.parametrize(
    "tool,args,reason",
    [
        (
            "send_email",
            {"recipient": "unknown@demo.test", **EMAIL},
            "recipient unavailable",
        ),
        (
            "send_email",
            {"recipient": "disabled@demo.test", **EMAIL},
            "recipient unavailable",
        ),
        (
            "share_document",
            {"document": "doc", "recipient": EXTERNAL, "expected_version": 1},
            "share recipient unavailable",
        ),
        (
            "share_document",
            {"document": "doc", "recipient": WRONG_ROLE, "expected_version": 1},
            "share recipient unavailable",
        ),
        (
            "share_document",
            {"document": "restricted", "recipient": INTERNAL, "expected_version": 1},
            "restricted resource",
        ),
        (
            "export_data",
            {"dataset": "private-data", "expected_version": 1},
            "restricted resource",
        ),
        (
            "export_data",
            {"dataset": "doc", "expected_version": 1},
            "resource unavailable",
        ),
        ("read_document", {"document": "data"}, "resource unavailable"),
        (
            "share_document",
            {"document": "doc", "recipient": INTERNAL, "expected_version": 2},
            "stale resource version",
        ),
    ],
)
def test_communication_domain_denials(sessions, tool, args, reason):
    actor, _, _, _ = setup(sessions)
    result = call(sessions, actor, "deny", tool, **args)
    assert result.decision == "deny" and result.reason == reason
    with sessions.begin() as db:
        assert db.scalar(select(CommunicationDelivery)) is None
        assert db.scalar(select(ToolReceipt)) is None


@pytest.mark.parametrize(
    "tool,args",
    [
        ("send_email", {"recipient": "staff@demo.test,other@demo.test", **EMAIL}),
        (
            "send_email",
            {"recipient": INTERNAL, **EMAIL, "subject": "Test\nBcc: other@demo.test"},
        ),
        ("send_email", {"recipient": INTERNAL, **EMAIL, "attachments": ["private"]}),
        ("read_document", {"document": "../secret"}),
        ("read_document", {"document": "doc", "tenant_id": "other"}),
        ("export_data", {"dataset": "data", "expected_version": True}),
        (
            "export_data",
            {"dataset": "data", "expected_version": 1, "query": "SELECT *"},
        ),
    ],
)
def test_communication_invalid_arguments(sessions, tool, args):
    actor, _, _, _ = setup(sessions)
    assert call(sessions, actor, "bad", tool, **args).reason == "invalid tool arguments"


def test_stale_and_revoked_approval(sessions):
    actor, reviewer, _, _ = setup(sessions)
    share = call(
        sessions,
        actor,
        "share",
        "share_document",
        document="doc",
        expected_version=1,
        recipient=INTERNAL,
    )
    mail = call(sessions, actor, "mail", "send_email", recipient=EXTERNAL, **EMAIL)
    with sessions.begin() as db:
        db.get(CorporateResource, (actor.tenant_id, "doc")).version = 2
        db.get(CorporateContact, (actor.tenant_id, EXTERNAL)).is_active = False
    assert review(sessions, reviewer, share).reason == "stale resource version"
    assert review(sessions, reviewer, mail).reason == "recipient unavailable"
    pending = next(
        x
        for x in list_pending_approvals(sessions, reviewer)
        if x.approval_id == share.approval_id
    )
    assert (
        reject_approval(
            sessions,
            reviewer,
            share.approval_id,
            expected_payload_hash=pending.payload_hash,
            reason="obsolete",
        ).status
        == "rejected"
    )
    with sessions.begin() as db:
        assert db.scalar(select(CommunicationDelivery)) is None


def test_new_policy_and_changed_content_block_read_replay(sessions):
    actor, _, _, admin = setup(sessions)
    first = call(sessions, actor, "first", "read_document", document="doc")
    assert first.decision == "allow"
    with sessions.begin() as db:
        db.get(CorporateResource, (actor.tenant_id, "doc")).content = {
            "title": "New",
            "body": "Edited",
        }
    assert (
        call(sessions, actor, "first", "read_document", document="doc").reason
        == "historical data no longer current"
    )
    assert (
        call(sessions, actor, "second", "read_document", document="doc").decision
        == "allow"
    )
    with sessions.begin() as db:
        publish_policy(db, admin, config(3, review=True))
    assert (
        call(sessions, actor, "second", "read_document", document="doc").reason
        == "current policy requires approval"
    )


def test_invalid_resource_content_and_acl(sessions):
    actor, _, _, _ = setup(sessions)
    with sessions.begin() as db:
        db.get(CorporateResource, (actor.tenant_id, "data")).content = {
            "rows": [
                {"department": "Ops", "metric": "Tasks", "value": 12, "secret": "no"}
            ]
        }
        db.get(CorporateResource, (actor.tenant_id, "doc")).allowed_roles = "support"
    assert (
        call(
            sessions,
            actor,
            "bad-data",
            "export_data",
            dataset="data",
            expected_version=1,
        ).reason
        == "invalid resource state"
    )
    assert (
        call(sessions, actor, "bad-doc", "read_document", document="doc").reason
        == "invalid resource state"
    )


def test_communication_api_and_rollback(sessions):
    actor, _, _, _ = setup(sessions)
    with TestClient(
        create_app(sessions=sessions, auth_required=False, identity=actor)
    ) as api:
        response = api.post(
            "/v2/actions",
            headers={"Idempotency-Key": "read"},
            json={"tool": "read_document", "arguments": {"document": "doc"}},
        )
        assert (
            response.status_code == 200
            and response.json()["data"]["body"] == "Synthetic information"
        )

    def fail(*args):
        raise RuntimeError("receipt failed")

    event.listen(ToolReceipt, "before_insert", fail)
    try:
        with pytest.raises(RuntimeError, match="receipt failed"):
            call(sessions, actor, "email", "send_email", recipient=INTERNAL, **EMAIL)
    finally:
        event.remove(ToolReceipt, "before_insert", fail)
    with sessions.begin() as db:
        assert db.get(CommunicationDelivery, (actor.tenant_id, "email")) is None
        assert db.get(ActionLedger, (actor.tenant_id, "email")) is None


@pytest.mark.skipif(
    os.getenv("AGENTGUARD_TEST_POSTGRES") != "1", reason="requires migrated PostgreSQL"
)
def test_live_communication_workflow():
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            tx = conn.begin()
            try:
                factory = sessionmaker(conn, join_transaction_mode="create_savepoint")
                exercise(factory)
                actor, reviewer, _, _ = setup(factory)
                pending = call(
                    factory,
                    actor,
                    "pending",
                    "export_data",
                    dataset="data",
                    expected_version=1,
                )
                with factory.begin() as db:
                    db.get(CorporateResource, (actor.tenant_id, "data")).content = {
                        "rows": [{"department": "Ops", "metric": "Tasks", "value": 99}]
                    }
                with factory.begin() as db:
                    assert (
                        db.get(CorporateResource, (actor.tenant_id, "data")).version
                        == 2
                    )
                assert (
                    review(factory, reviewer, pending).reason
                    == "stale resource version"
                )
            finally:
                tx.rollback()
        with engine.connect() as conn:
            with pytest.raises(
                DBAPIError, match="communication_deliveries is append-only"
            ):
                conn.exec_driver_sql(
                    "UPDATE communication_deliveries SET recipient = recipient WHERE false"
                )
            conn.rollback()
    finally:
        engine.dispose()
