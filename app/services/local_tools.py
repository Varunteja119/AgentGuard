"""Common local execution receipt, policy and replay helpers."""

from pydantic import ValidationError
from sqlalchemy import and_, select

from app.models import ActionLedger, Approval, ToolReceipt
from app.schemas.actions import ToolResult
from app.services.policies import POLICY_ADMIN_ROLE
from app.services.policy_engine import APPROVER_ROLE
from app.services.postgres import PriorSnapshot, payload_digest


class LocalToolHandler:
    def __init__(self, name, command_type):
        self.name = name
        self.command_type = command_type

    def load_prior(self, db, tenant, request_id):
        row = db.execute(
            select(ActionLedger, Approval, ToolReceipt)
            .outerjoin(
                Approval,
                and_(
                    Approval.tenant_id == ActionLedger.tenant_id,
                    Approval.request_id == ActionLedger.request_id,
                ),
            )
            .outerjoin(
                ToolReceipt,
                and_(
                    ToolReceipt.tenant_id == ActionLedger.tenant_id,
                    ToolReceipt.request_id == ActionLedger.request_id,
                ),
            )
            .where(
                ActionLedger.tenant_id == tenant, ActionLedger.request_id == request_id
            )
            .execution_options(populate_existing=True)
        ).one_or_none()
        return PriorSnapshot(row[0], tuple(row[1:])) if row else PriorSnapshot(None)

    def role_allowed(self, role, config):
        rule = (config.tools or {}).get(self.name)
        return (
            rule is not None
            and role not in (APPROVER_ROLE, POLICY_ADMIN_ROLE)
            and role in rule.allowed_roles
        )

    def metadata(self, config):
        return {"require_approval": config.tools[self.name].require_approval}

    def allowed_status(self, queued):
        return "succeeded"

    def persist_receipt(self, db, key, data):
        db.add(ToolReceipt(**key, result=data, result_hash=payload_digest(data)))
        return data

    def replay(self, snapshot, action):
        ledger = snapshot.ledger
        approval, receipt = snapshot.details
        if ledger.decision == "review":
            if approval is None or approval.requested_by != ledger.actor_id:
                return None
            status = {
                "pending": "pending",
                "approved": "succeeded",
                "rejected": "not_executed",
                "expired": "not_executed",
                "cancelled": "not_executed",
            }.get(approval.status)
            if (
                approval.status == "cancelled"
                and approval.cancelled_by != ledger.actor_id
            ):
                return None
        else:
            if approval is not None:
                return None
            status = {"allow": "succeeded", "deny": "not_executed"}.get(ledger.decision)
        if (
            status is None
            or status != ledger.execution_status
            or (receipt is not None) != (status == "succeeded")
        ):
            return None
        data = None
        if receipt is not None:
            try:
                data = self.validate_receipt(action, receipt.result)
            except ValidationError:
                return None
            if data is None or payload_digest(data) != receipt.result_hash:
                return None
        return ToolResult(
            decision="replay",
            reason=f"{ledger.decision} {ledger.reason}",
            execution_status=status,
            approval_status=approval.status if approval else None,
            approval_id=approval.approval_id if approval else None,
            data=data,
        )
