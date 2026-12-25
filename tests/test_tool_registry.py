import os
from typing import Literal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from test_gateway import policy_config, setup_shop

from app.database import create_db_engine
from app.main import create_app
from app.models import ActionLedger, AuditLog, Base, Order, Refund
from app.schemas.actions import Action, Result, ToolCommand
from app.schemas.policies import PolicyConfig
from app.schemas.tools import ToolProposal
from app.services.policies import ActivePolicy, publish_policy
from app.services.policy_engine import ActorContext, authorize_tool_policy
from app.services.postgres import PriorSnapshot, evaluate_command, submit_action
from app.services.tool_registry import available_tools, dispatch_tool, planned_tools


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


def test_catalog_preserves_scope_without_enabling_unimplemented_tools():
    catalog = planned_tools()
    assert len(catalog) == 3 and all(len(names) == 4 for names in catalog.values())
    assert len({name for names in catalog.values() for name in names}) == 12
    tools = available_tools()
    assert [tool["name"] for tool in tools] == [
        "issue_refund",
        "get_order",
        "cancel_order",
        "update_address",
        "send_email",
        "read_document",
        "share_document",
        "export_data",
        "get_expense",
        "submit_expense",
        "approve_expense",
        "process_payment",
    ]
    assert set(tools[0]["input_schema"]["properties"]) == {"order", "amount"}
    assert tools[0]["input_schema"]["additionalProperties"] is False


def test_v1_v2_share_same_ledger_and_idempotency(sessions):
    identity = setup_shop(sessions)[0]
    with TestClient(
        create_app(sessions=sessions, auth_required=False, identity=identity)
    ) as api:
        assert api.get("/v2/tools").json()["tools"] == available_tools()
        headers = {"Idempotency-Key": "one"}
        old = api.post(
            "/v1/actions",
            json={"tool": "refund", "order": "A", "amount": 5000},
            headers=headers,
        ).json()
        new = api.post(
            "/v2/actions",
            json={"tool": "issue_refund", "arguments": {"order": "A", "amount": 5000}},
            headers=headers,
        ).json()
        changed = api.post(
            "/v2/actions",
            json={"tool": "issue_refund", "arguments": {"order": "A", "amount": 1}},
            headers=headers,
        ).json()
        assert old["decision"] == "allow" and new["decision"] == "replay"
        assert changed["reason"] == "request ID conflict"
        assert (
            old["trace_recording_status"] == new["trace_recording_status"] == "recorded"
        )
    with sessions.begin() as db:
        assert len(db.scalars(select(Refund)).all()) == 1
        ledger = db.get(ActionLedger, (identity.tenant_id, "one"))
        assert ledger.payload == {"tool": "refund", "order": "A", "amount": 5000}


@pytest.mark.parametrize(
    "tool,args",
    [
        ("get_expense", {"order": "A"}),
        ("approve_expense", {"expense": "A"}),
        ("unknown_tool", {}),
        ("issue_refund", {"order": "A", "amount": 1, "role": "admin"}),
        ("issue_refund", {"order": "A", "amount": True}),
        ("issue_refund", {"order": "A", "amount": "1"}),
    ],
)
def test_disabled_or_invalid_v2_proposal_does_not_execute(sessions, tool, args):
    identity = setup_shop(sessions)[0]
    result = dispatch_tool(
        sessions, identity, "one", ToolProposal(tool=tool, arguments=args)
    )
    assert result.decision == "deny" and result.execution_status == "not_executed"
    with sessions.begin() as db:
        assert db.scalar(select(Refund)) is None
        assert db.scalar(select(ActionLedger)) is None
        event = db.scalar(
            select(AuditLog).where(AuditLog.event_type == "tool_proposal_rejected")
        )
        assert (
            event.tenant_id == identity.tenant_id
            and event.event_metadata["tool"] == tool
        )


def test_optional_tool_policy_preserves_legacy_dump_and_cannot_override_refund():
    data = policy_config().model_dump()
    assert "tools" not in data
    section = {"get_order": {"allowed_roles": ["support"], "require_approval": False}}
    current = PolicyConfig.model_validate(data | {"tools": section})
    assert current.model_dump()["tools"] == section
    for invalid in [
        None,
        {"issue_refund": section["get_order"]},
        {"unknown": section["get_order"]},
        {"get_order": {"allowed_roles": ["*"]}},
    ]:
        with pytest.raises(ValidationError):
            PolicyConfig.model_validate(data | {"tools": invalid})


def test_common_tool_policy_is_fail_closed_and_tenant_scoped():
    tenant = uuid4()
    actor = ActorContext(tenant, "support", True, True)
    old = ActivePolicy(uuid4(), tenant, policy_config())
    assert authorize_tool_policy(actor, "get_order", old).decision == "deny"
    config = PolicyConfig.model_validate(
        policy_config().model_dump()
        | {
            "tools": {
                "get_order": {"allowed_roles": ["support"], "require_approval": False},
                "cancel_order": {
                    "allowed_roles": ["support"],
                    "require_approval": True,
                },
            }
        }
    )
    policy = ActivePolicy(uuid4(), tenant, config)
    assert authorize_tool_policy(actor, "get_order", policy).decision == "allow"
    assert authorize_tool_policy(actor, "cancel_order", policy).decision == "review"
    assert (
        authorize_tool_policy(
            ActorContext(uuid4(), "support", True, True), "get_order", policy
        ).decision
        == "deny"
    )
    assert (
        authorize_tool_policy(
            ActorContext(tenant, "policy_admin", True, True), "get_order", policy
        ).decision
        == "deny"
    )


class ProbeCommand(ToolCommand):
    tool: Literal["get_order"] = "get_order"
    order: str


class ProbeHandler:
    """Test-only nonfinancial handler proving the core no longer requires amount."""

    command_type = ProbeCommand

    def load_prior(self, db, tenant, request_id):
        return PriorSnapshot(db.get(ActionLedger, (tenant, request_id)))

    def role_allowed(self, role, config):
        return role in config.tools["get_order"].allowed_roles

    def metadata(self, config):
        return {}

    def decide(self, db, actor, action, active):
        verdict = authorize_tool_policy(actor, action.tool, active)
        if verdict.decision != "allow":
            return verdict
        if db.get(Order, (actor.tenant_id, action.order)) is None:
            return Result(decision="deny", reason="order unavailable")
        return verdict

    def replay(self, snapshot, action):
        return Result(
            decision="replay",
            reason="recorded probe",
            execution_status=snapshot.ledger.execution_status,
        )

    def allowed_status(self, queued):
        return "succeeded"

    def apply_allowed(self, db, key, action, queued):
        pass  # Synthetic read-only probe; never registered in the API.


def test_shared_transaction_accepts_nonfinancial_command_and_conflicts_with_refund(
    sessions,
):
    identity, _, _, admin = setup_shop(sessions)
    with sessions.begin() as db:
        publish_policy(
            db,
            admin,
            PolicyConfig.model_validate(
                policy_config(2).model_dump()
                | {
                    "tools": {
                        "get_order": {
                            "allowed_roles": ["support"],
                            "require_approval": False,
                        },
                        "get_expense": {
                            "allowed_roles": ["support"],
                            "require_approval": False,
                        },
                    }
                }
            ),
        )
    command = ProbeCommand(order="A")
    # A generic role grant alone cannot activate finance without domain limits.
    assert (
        dispatch_tool(
            sessions,
            identity,
            "disabled",
            ToolProposal(tool="get_expense", arguments={"expense": "A"}),
        ).reason
        == "finance policy unavailable"
    )
    with sessions.begin() as db:
        assert (
            evaluate_command(
                db, identity, "shared-key", command, ProbeHandler()
            ).decision
            == "allow"
        )
    with sessions.begin() as db:
        assert (
            evaluate_command(
                db, identity, "shared-key", command, ProbeHandler()
            ).decision
            == "replay"
        )
    assert (
        submit_action(
            sessions,
            identity,
            "shared-key",
            Action(tool="refund", order="A", amount=5000),
        ).reason
        == "request ID conflict"
    )
    with sessions.begin() as db:
        ledger = db.get(ActionLedger, (identity.tenant_id, "shared-key"))
        assert ledger.payload == {"tool": "get_order", "order": "A"}
        assert db.scalar(select(Refund)) is None


@pytest.mark.skipif(
    os.environ.get("AGENTGUARD_TEST_POSTGRES") != "1",
    reason="requires migrated local PostgreSQL",
)
def test_live_v2_dispatch_reuses_postgres_refund_history():
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            transaction = conn.begin()
            try:
                factory = sessionmaker(conn, join_transaction_mode="create_savepoint")
                identity = setup_shop(factory)[0]
                result = dispatch_tool(
                    factory,
                    identity,
                    "same",
                    ToolProposal(
                        tool="issue_refund", arguments={"order": "A", "amount": 5000}
                    ),
                )
                assert result.decision == "allow"
                assert (
                    submit_action(
                        factory,
                        identity,
                        "same",
                        Action(tool="refund", order="A", amount=5000),
                    ).decision
                    == "replay"
                )
            finally:
                transaction.rollback()
    finally:
        engine.dispose()
