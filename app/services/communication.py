"""Local, tenant-scoped corporate tools with deterministic disclosure safeguards."""

from types import MappingProxyType

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import and_, select

from app.models import (
    ActionLedger,
    Approval,
    CommunicationDelivery,
    CorporateContact,
    CorporateResource,
    ToolReceipt,
)
from app.schemas.actions import Result
from app.schemas.communication import (
    DatasetContent,
    DocumentContent,
    DocumentReceipt,
    EmailReceipt,
    ExportDataCommand,
    ExportReceipt,
    ReadDocumentCommand,
    SendEmailCommand,
    ShareDocumentCommand,
    ShareReceipt,
)
from app.schemas.policies import Role
from app.services.local_tools import LocalToolHandler
from app.services.policy_engine import authorize_tool_policy
from app.services.postgres import PriorSnapshot, evaluate_command

ROLES = TypeAdapter(list[Role])


class CommunicationHandler(LocalToolHandler):
    def load_prior(self, db, tenant, request_id):
        row = db.execute(
            select(ActionLedger, Approval, ToolReceipt, CommunicationDelivery)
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
            .outerjoin(
                CommunicationDelivery,
                and_(
                    CommunicationDelivery.tenant_id == ActionLedger.tenant_id,
                    CommunicationDelivery.request_id == ActionLedger.request_id,
                ),
            )
            .where(
                ActionLedger.tenant_id == tenant, ActionLedger.request_id == request_id
            )
            .execution_options(populate_existing=True)
        ).one_or_none()
        return PriorSnapshot(row[0], tuple(row[1:])) if row else PriorSnapshot(None)

    def resource(self, db, actor, action):
        kind = "dataset" if self.name == "export_data" else "document"
        identifier = action.dataset if kind == "dataset" else action.document
        resource = db.get(
            CorporateResource,
            (actor.tenant_id, identifier),
            with_for_update=True,
            populate_existing=True,
        )
        if resource is None or not resource.is_active or resource.kind != kind:
            return None, "resource unavailable"
        try:
            roles = ROLES.validate_python(resource.allowed_roles, strict=True)
            if not roles or len(roles) != len(set(roles)) or actor.role not in roles:
                return None, "resource unavailable"
            self.resource_data(resource)
        except ValidationError:
            return None, "invalid resource state"
        if resource.classification not in ("internal", "restricted"):
            return None, "invalid classification"
        if (
            self.name in ("share_document", "export_data")
            and resource.classification != "internal"
        ):
            return None, "restricted resource"
        if (
            self.name in ("share_document", "export_data")
            and resource.version != action.expected_version
        ):
            return None, "stale resource version"
        return resource, None

    @staticmethod
    def resource_data(resource):
        if resource.kind == "dataset":
            content = DatasetContent.model_validate(resource.content).model_dump()
            return ExportReceipt(
                dataset=resource.resource_id, version=resource.version, **content
            ).model_dump()
        content = DocumentContent.model_validate(resource.content).model_dump()
        return DocumentReceipt(
            document=resource.resource_id, version=resource.version, **content
        ).model_dump()

    @staticmethod
    def contact(db, tenant, recipient):
        contact = db.get(
            CorporateContact,
            (tenant, recipient),
            with_for_update=True,
            populate_existing=True,
        )
        return contact if contact is not None and contact.is_active else None

    def decide(self, db, actor, action, active):
        verdict = authorize_tool_policy(actor, self.name, active)
        if verdict.decision == "deny":
            return verdict
        if self.name == "send_email":
            contact = self.contact(db, actor.tenant_id, action.recipient)
            if contact is None:
                return Result(decision="deny", reason="recipient unavailable")
            if not contact.is_internal:
                return Result(
                    decision="review", reason="external email requires approval"
                )
            return verdict
        resource, error = self.resource(db, actor, action)
        if error:
            return Result(decision="deny", reason=error)
        if self.name == "share_document":
            contact = self.contact(db, actor.tenant_id, action.recipient)
            if (
                contact is None
                or not contact.is_internal
                or contact.role not in resource.allowed_roles
            ):
                return Result(decision="deny", reason="share recipient unavailable")
            exists = db.scalar(
                select(CommunicationDelivery).where(
                    CommunicationDelivery.tenant_id == actor.tenant_id,
                    CommunicationDelivery.resource_id == resource.resource_id,
                    CommunicationDelivery.resource_version == resource.version,
                    CommunicationDelivery.recipient == action.recipient,
                )
            )
            if exists is not None:
                return Result(decision="deny", reason="document version already shared")
            return Result(
                decision="review", reason="document sharing requires approval"
            )
        if self.name == "export_data":
            return Result(decision="review", reason="data export requires approval")
        return verdict

    def apply_allowed(self, db, key, action, queued):
        if self.name == "send_email":
            db.add(
                CommunicationDelivery(**key, kind="email", recipient=action.recipient)
            )
            data = EmailReceipt(recipient=action.recipient).model_dump()
        elif self.name == "share_document":
            db.add(
                CommunicationDelivery(
                    **key,
                    kind="share",
                    recipient=action.recipient,
                    resource_id=action.document,
                    resource_version=action.expected_version,
                )
            )
            data = ShareReceipt(
                document=action.document,
                version=action.expected_version,
                recipient=action.recipient,
            ).model_dump()
        else:
            identifier = (
                action.dataset if self.name == "export_data" else action.document
            )
            data = self.resource_data(
                db.get(CorporateResource, (key["tenant_id"], identifier))
            )
        return self.persist_receipt(db, key, data)

    def validate_receipt(self, action, data):
        if self.name == "send_email":
            data = EmailReceipt.model_validate(data).model_dump()
            return data if data["recipient"] == action.recipient else None
        if self.name == "read_document":
            data = DocumentReceipt.model_validate(data).model_dump()
            return data if data["document"] == action.document else None
        if self.name == "share_document":
            data = ShareReceipt.model_validate(data).model_dump()
            return (
                data
                if data
                == ShareReceipt(
                    document=action.document,
                    version=action.expected_version,
                    recipient=action.recipient,
                ).model_dump()
                else None
            )
        data = ExportReceipt.model_validate(data).model_dump()
        return (
            data
            if data["dataset"] == action.dataset
            and data["version"] == action.expected_version
            else None
        )

    def replay(self, snapshot, action):
        approval, receipt, delivery = snapshot.details
        result = super().replay(
            PriorSnapshot(snapshot.ledger, (approval, receipt)), action
        )
        if result is None:
            return None
        needs_delivery = result.execution_status == "succeeded" and self.name in (
            "send_email",
            "share_document",
        )
        if (delivery is not None) != needs_delivery:
            return None
        if delivery is not None:
            expected = (
                ("email", None, None)
                if self.name == "send_email"
                else ("share", action.document, action.expected_version)
            )
            if (
                delivery.kind,
                delivery.resource_id,
                delivery.resource_version,
            ) != expected or delivery.recipient != action.recipient:
                return None
        return result

    def replay_denial(self, db, actor, active, action, snapshot, result):
        # A historical receipt is not a permanent permission to disclose data.
        if not result.data or self.name not in ("read_document", "export_data"):
            return None
        resource, error = self.resource(db, actor, action)
        if error:
            return error
        if self.resource_data(resource) != result.data:
            return "historical data no longer current"
        if (
            active.config.tools[self.name].require_approval
            and snapshot.ledger.decision != "review"
        ):
            return "current policy requires approval"
        return None


COMMUNICATION_HANDLERS = MappingProxyType(
    {
        "send_email": CommunicationHandler("send_email", SendEmailCommand),
        "read_document": CommunicationHandler("read_document", ReadDocumentCommand),
        "share_document": CommunicationHandler("share_document", ShareDocumentCommand),
        "export_data": CommunicationHandler("export_data", ExportDataCommand),
    }
)


def submit_communication_tool(sessions, identity, request_id, action, *, queued=False):
    with sessions.begin() as db:
        return evaluate_command(
            db,
            identity,
            request_id,
            action,
            COMMUNICATION_HANDLERS[action.tool],
            queued=queued,
        )
