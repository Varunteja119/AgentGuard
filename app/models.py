"""Phase 2C schema. Only Alembic should create persistent tables."""

from uuid import uuid4

from sqlalchemy import (
    CHAR,
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, mapped_column, relationship

DOCUMENT = JSON().with_variant(JSONB(), "postgresql")
TIME = DateTime(timezone=True)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
        }
    )
    created_at = mapped_column(TIME, nullable=False, server_default=func.now())


def identifier():
    return mapped_column(Uuid, primary_key=True, default=uuid4)


def tenant_key(primary=False):
    return mapped_column(
        Uuid, ForeignKey("tenants.tenant_id"), primary_key=primary, nullable=False
    )


def scoped_fk(table, column, local=None):
    return ForeignKeyConstraint(
        ["tenant_id", local or column], [f"{table}.tenant_id", f"{table}.{column}"]
    )


def actor_fk(local="actor_id"):
    return scoped_fk("actors", "actor_id", local)


class Tenant(Base):
    __tablename__ = "tenants"
    tenant_id = identifier()
    name = mapped_column(String(200), nullable=False)
    is_active = mapped_column(Boolean, nullable=False, server_default=true())
    actors = relationship("Actor", viewonly=True)
    orders = relationship("Order", viewonly=True)


class Actor(Base):
    __tablename__ = "actors"
    tenant_id = tenant_key(True)
    actor_id = identifier()
    name = mapped_column(String(200), nullable=False)
    actor_type = mapped_column(String(16), nullable=False)
    role = mapped_column(String(64), nullable=False)
    is_active = mapped_column(Boolean, nullable=False, server_default=true())
    __table_args__ = (
        CheckConstraint("actor_type IN ('human','agent','service')", name="actor_type"),
    )


class Order(Base):
    __tablename__ = "orders"
    tenant_id = tenant_key(True)
    order_id = mapped_column(String(128), primary_key=True)
    paid_amount = mapped_column(BigInteger, nullable=False)
    currency = mapped_column(CHAR(3), nullable=False)
    status = mapped_column(String(16), nullable=False, server_default="unknown")
    version = mapped_column(Integer, nullable=False, server_default="1")
    shipping_address = mapped_column(String(500))
    refunds = relationship("Refund", viewonly=True)
    __table_args__ = (
        CheckConstraint("paid_amount > 0", name="positive_payment"),
        CheckConstraint(
            "status IN ('unknown','processing','shipped','delivered','cancelled')",
            name="status",
        ),
        CheckConstraint("version > 0", name="positive_version"),
    )


class CorporateContact(Base):
    __tablename__ = "corporate_contacts"
    tenant_id = tenant_key(True)
    address = mapped_column(String(254), primary_key=True)
    is_internal = mapped_column(Boolean, nullable=False)
    is_active = mapped_column(Boolean, nullable=False, server_default=true())
    role = mapped_column(String(64))
    __table_args__ = (
        CheckConstraint("NOT is_internal OR role IS NOT NULL", name="internal_role"),
    )


class CorporateResource(Base):
    __tablename__ = "corporate_resources"
    tenant_id = tenant_key(True)
    resource_id = mapped_column(String(128), primary_key=True)
    kind = mapped_column(String(16), nullable=False)
    classification = mapped_column(String(16), nullable=False)
    allowed_roles = mapped_column(DOCUMENT, nullable=False)
    content = mapped_column(DOCUMENT, nullable=False)
    version = mapped_column(Integer, nullable=False, server_default="1")
    is_active = mapped_column(Boolean, nullable=False, server_default=true())
    __table_args__ = (
        CheckConstraint("kind IN ('document','dataset')", name="kind"),
        CheckConstraint(
            "classification IN ('internal','restricted')", name="classification"
        ),
        CheckConstraint("version > 0", name="positive_version"),
    )


class PolicyVersion(Base):
    __tablename__ = "policy_versions"
    policy_version_id = identifier()
    tenant_id = tenant_key()
    version = mapped_column(Integer, nullable=False)
    configuration = mapped_column(DOCUMENT, nullable=False)
    created_by = mapped_column(Uuid, nullable=False)
    activated_at = mapped_column(TIME)
    __table_args__ = (
        actor_fk("created_by"),
        UniqueConstraint("tenant_id", "version"),
        UniqueConstraint("tenant_id", "policy_version_id"),
        CheckConstraint("version > 0", name="positive_version"),
    )


class ActionLedger(Base):
    __tablename__ = "action_ledger"
    tenant_id = tenant_key(True)
    request_id = mapped_column(String(128), primary_key=True)
    actor_id = mapped_column(Uuid, nullable=False)
    tool_name = mapped_column(String(64), nullable=False)
    payload = mapped_column(DOCUMENT, nullable=False)
    payload_hash = mapped_column(String(64), nullable=False)
    decision = mapped_column(String(16), nullable=False)
    reason = mapped_column(Text, nullable=False)
    execution_status = mapped_column(
        String(32), nullable=False, server_default="not_executed"
    )
    policy_version_id = mapped_column(Uuid)
    updated_at = mapped_column(
        TIME, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    requester = relationship("Actor", viewonly=True)
    policy = relationship("PolicyVersion", viewonly=True)
    refund = relationship("Refund", viewonly=True, uselist=False)
    approval = relationship("Approval", viewonly=True, uselist=False)
    events = relationship("AuditLog", viewonly=True)
    __table_args__ = (
        actor_fk(),
        scoped_fk("policy_versions", "policy_version_id"),
        UniqueConstraint("tenant_id", "request_id", "actor_id"),
        Index(
            "ix_action_ledger_tenant_created_request",
            "tenant_id",
            "created_at",
            "request_id",
        ),
        Index(
            "ix_action_ledger_tenant_actor_created_request",
            "tenant_id",
            "actor_id",
            "created_at",
            "request_id",
        ),
        CheckConstraint("decision IN ('allow','deny','review')", name="decision"),
        CheckConstraint(
            "execution_status IN ('not_executed','pending','executing','succeeded','failed','uncertain')",
            name="execution_status",
        ),
        CheckConstraint(
            "decision <> 'deny' OR execution_status = 'not_executed'",
            name="deny_blocks_execution",
        ),
    )


class FinanceBeneficiary(Base):
    __tablename__ = "finance_beneficiaries"
    tenant_id = tenant_key(True)
    payee_id = mapped_column(String(128), primary_key=True)
    name = mapped_column(String(200), nullable=False)
    is_active = mapped_column(Boolean, nullable=False, server_default=true())


class Expense(Base):
    __tablename__ = "expenses"
    tenant_id = tenant_key(True)
    expense_id = mapped_column(String(128), primary_key=True)
    payee_id = mapped_column(String(128), nullable=False)
    amount = mapped_column(BigInteger, nullable=False)
    currency = mapped_column(CHAR(3), nullable=False)
    description = mapped_column(String(500), nullable=False)
    submitted_by = mapped_column(Uuid, nullable=False)
    submission_request_id = mapped_column(String(128), nullable=False)
    approved_by = mapped_column(Uuid)
    approval_request_id = mapped_column(String(128))
    status = mapped_column(String(16), nullable=False, server_default="submitted")
    version = mapped_column(Integer, nullable=False, server_default="1")
    __table_args__ = (
        scoped_fk("finance_beneficiaries", "payee_id"),
        actor_fk("submitted_by"),
        actor_fk("approved_by"),
        scoped_fk("action_ledger", "request_id", "submission_request_id"),
        scoped_fk("action_ledger", "request_id", "approval_request_id"),
        UniqueConstraint("tenant_id", "submission_request_id"),
        UniqueConstraint("tenant_id", "approval_request_id"),
        CheckConstraint("amount > 0 AND currency = 'AED'", name="payment_fields"),
        CheckConstraint(
            "(status = 'submitted' AND version = 1 AND approved_by IS NULL AND approval_request_id IS NULL) OR (status = 'approved' AND version = 2 AND approved_by IS NOT NULL AND approval_request_id IS NOT NULL) OR (status = 'paid' AND version = 3 AND approved_by IS NOT NULL AND approval_request_id IS NOT NULL)",
            name="state_fields",
        ),
        CheckConstraint("submitted_by <> approved_by", name="independent_approval"),
    )


class ExpensePayment(Base):
    """One local payment receipt per expense; no real money transfer."""

    __tablename__ = "expense_payments"
    tenant_id = tenant_key(True)
    expense_id = mapped_column(String(128), primary_key=True)
    request_id = mapped_column(String(128), nullable=False)
    payee_id = mapped_column(String(128), nullable=False)
    amount = mapped_column(BigInteger, nullable=False)
    currency = mapped_column(CHAR(3), nullable=False)
    reviewed_by = mapped_column(Uuid, nullable=False)
    __table_args__ = (
        scoped_fk("expenses", "expense_id"),
        scoped_fk("finance_beneficiaries", "payee_id"),
        scoped_fk("action_ledger", "request_id"),
        actor_fk("reviewed_by"),
        UniqueConstraint("tenant_id", "request_id"),
        CheckConstraint("amount > 0 AND currency = 'AED'", name="payment_fields"),
    )


class CommunicationDelivery(Base):
    """Local email outbox or document-version sharing grant; no network send."""

    __tablename__ = "communication_deliveries"
    tenant_id = tenant_key(True)
    request_id = mapped_column(String(128), primary_key=True)
    kind = mapped_column(String(16), nullable=False)
    recipient = mapped_column(String(254), nullable=False)
    resource_id = mapped_column(String(128))
    resource_version = mapped_column(Integer)
    __table_args__ = (
        scoped_fk("action_ledger", "request_id"),
        scoped_fk("corporate_contacts", "address", "recipient"),
        scoped_fk("corporate_resources", "resource_id"),
        UniqueConstraint("tenant_id", "resource_id", "resource_version", "recipient"),
        CheckConstraint(
            "(kind = 'email' AND resource_id IS NULL AND resource_version IS NULL) OR (kind = 'share' AND resource_id IS NOT NULL AND resource_version IS NOT NULL AND resource_version > 0)",
            name="delivery_fields",
        ),
    )


class ToolReceipt(Base):
    """Immutable result of a completed local tool action, scoped to its ledger."""

    __tablename__ = "tool_receipts"
    tenant_id = tenant_key(True)
    request_id = mapped_column(String(128), primary_key=True)
    result = mapped_column(DOCUMENT, nullable=False)
    result_hash = mapped_column(String(64), nullable=False)
    __table_args__ = (scoped_fk("action_ledger", "request_id"),)


class AgentTrace(Base):
    """One historical gateway submission attempt, independent of ledger creation."""

    __tablename__ = "agent_traces"
    tenant_id = tenant_key(True)
    trace_id = identifier()
    actor_id = mapped_column(Uuid, nullable=False)
    request_id = mapped_column(String(128), nullable=False)
    payload = mapped_column(DOCUMENT, nullable=False)
    payload_hash = mapped_column(String(64), nullable=False)
    protocol = mapped_column(String(2), nullable=False, server_default="v1")
    status = mapped_column(String(32), nullable=False, server_default="prepared")
    result = mapped_column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")
    )
    completed_at = mapped_column(TIME)
    ledger_request_id = mapped_column(String(128))
    __table_args__ = (
        actor_fk(),
        CheckConstraint("protocol IN ('v1','v2')", name="protocol"),
        ForeignKeyConstraint(
            ["tenant_id", "ledger_request_id", "actor_id"],
            [
                "action_ledger.tenant_id",
                "action_ledger.request_id",
                "action_ledger.actor_id",
            ],
        ),
        CheckConstraint(
            "status IN ('prepared','gateway_result','gateway_unconfirmed')",
            name="status",
        ),
        CheckConstraint(
            "(status = 'prepared' AND completed_at IS NULL AND result IS NULL AND ledger_request_id IS NULL) OR "
            "(status = 'gateway_result' AND completed_at IS NOT NULL AND result IS NOT NULL) OR "
            "(status = 'gateway_unconfirmed' AND completed_at IS NOT NULL AND result IS NULL)",
            name="outcome_fields",
        ),
        CheckConstraint(
            "ledger_request_id IS NULL OR ledger_request_id = request_id",
            name="ledger_request",
        ),
        Index(
            "ix_agent_traces_tenant_request", "tenant_id", "request_id", "created_at"
        ),
        Index("ix_agent_traces_tenant_actor", "tenant_id", "actor_id", "created_at"),
    )


class Refund(Base):
    __tablename__ = "refunds"
    refund_id = identifier()
    tenant_id = tenant_key()
    order_id = mapped_column(String(128), nullable=False)
    request_id = mapped_column(String(128), nullable=False)
    amount = mapped_column(BigInteger, nullable=False)
    __table_args__ = (
        scoped_fk("orders", "order_id"),
        scoped_fk("action_ledger", "request_id"),
        UniqueConstraint("tenant_id", "request_id"),
        CheckConstraint("amount > 0", name="positive_amount"),
    )


class ExecutionJob(Base):
    __tablename__ = "execution_jobs"
    tenant_id = tenant_key(True)
    request_id = mapped_column(String(128), primary_key=True)
    order_id = mapped_column(String(128), nullable=False)
    amount = mapped_column(BigInteger, nullable=False)
    status = mapped_column(String(32), nullable=False, server_default="pending")
    claim_token = mapped_column(Uuid)
    claimed_at = mapped_column(TIME)
    provider_reference = mapped_column(Uuid)
    provider_id = mapped_column(Uuid)
    attempt_count = mapped_column(Integer, nullable=False, server_default="0")
    updated_at = mapped_column(
        TIME, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    __table_args__ = (
        scoped_fk("action_ledger", "request_id"),
        scoped_fk("orders", "order_id"),
        CheckConstraint("amount > 0", name="positive_amount"),
        CheckConstraint("attempt_count BETWEEN 0 AND 3", name="attempt_count"),
        UniqueConstraint("provider_id", "provider_reference"),
        CheckConstraint(
            "status IN ('pending','executing','succeeded','failed','uncertain')",
            name="status",
        ),
        CheckConstraint(
            "(status = 'pending' AND claim_token IS NULL AND claimed_at IS NULL) OR (status <> 'pending' AND claim_token IS NOT NULL AND claimed_at IS NOT NULL)",
            name="claim_fields",
        ),
        CheckConstraint(
            "(status <> 'succeeded' OR provider_reference IS NOT NULL) AND (status NOT IN ('pending','executing','uncertain') OR provider_reference IS NULL)",
            name="receipt_fields",
        ),
        Index("ix_execution_jobs_queue", "status", "created_at"),
        Index("ix_execution_jobs_reservations", "tenant_id", "order_id", "status"),
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"
    audit_id = identifier()
    tenant_id = tenant_key()
    actor_id = mapped_column(Uuid, nullable=False)
    role_snapshot = mapped_column(String(64), nullable=False)
    request_id = mapped_column(String(128))
    event_type = mapped_column(String(64), nullable=False)
    decision = mapped_column(String(32))
    reason = mapped_column(Text, nullable=False)
    policy_version_id = mapped_column(Uuid)
    event_metadata = mapped_column("metadata", DOCUMENT, nullable=False, default=dict)
    __table_args__ = (
        actor_fk(),
        scoped_fk("action_ledger", "request_id"),
        scoped_fk("policy_versions", "policy_version_id"),
        Index(
            "ix_audit_logs_tenant_created_audit", "tenant_id", "created_at", "audit_id"
        ),
        Index(
            "ix_audit_logs_tenant_actor_created_audit",
            "tenant_id",
            "actor_id",
            "created_at",
            "audit_id",
        ),
    )


class Approval(Base):
    __tablename__ = "approvals"
    approval_id = identifier()
    tenant_id = tenant_key()
    request_id = mapped_column(String(128), nullable=False)
    requested_by = mapped_column(Uuid, nullable=False)
    reviewed_by = mapped_column(Uuid)
    status = mapped_column(String(16), nullable=False, server_default="pending")
    comments = mapped_column(Text)
    reviewed_at = mapped_column(TIME)
    expires_at = mapped_column(TIME, nullable=False)
    cancelled_by = mapped_column(Uuid)
    cancelled_at = mapped_column(TIME)
    reviewer = relationship(
        "Actor",
        primaryjoin="and_(Approval.tenant_id == Actor.tenant_id, Approval.reviewed_by == Actor.actor_id)",
        viewonly=True,
    )
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "request_id", "requested_by"],
            [
                "action_ledger.tenant_id",
                "action_ledger.request_id",
                "action_ledger.actor_id",
            ],
        ),
        actor_fk("reviewed_by"),
        actor_fk("cancelled_by"),
        UniqueConstraint("tenant_id", "request_id"),
        Index("ix_approvals_tenant_status_expiry", "tenant_id", "status", "expires_at"),
        Index(
            "ix_approvals_tenant_requester_created",
            "tenant_id",
            "requested_by",
            "created_at",
            "approval_id",
        ),
        CheckConstraint("requested_by <> reviewed_by", name="independent_review"),
        CheckConstraint("expires_at > created_at", name="expiry"),
        CheckConstraint(
            "status IN ('pending','approved','rejected','expired','cancelled')",
            name="status",
        ),
        CheckConstraint(
            """(status IN ('approved','rejected') AND reviewed_by IS NOT NULL
            AND reviewed_at IS NOT NULL AND reviewed_at >= created_at AND reviewed_at < expires_at)
            OR (status NOT IN ('approved','rejected') AND reviewed_by IS NULL AND reviewed_at IS NULL)""",
            name="review_fields",
        ),
        CheckConstraint(
            """(status = 'cancelled' AND cancelled_by IS NOT NULL AND cancelled_at IS NOT NULL
            AND cancelled_at >= created_at) OR (status <> 'cancelled' AND cancelled_by IS NULL AND cancelled_at IS NULL)""",
            name="cancel_fields",
        ),
    )


class ApiCredential(Base):
    __tablename__ = "api_credentials"
    key_hash = mapped_column(CHAR(64), primary_key=True)
    tenant_id = tenant_key()
    actor_id = mapped_column(Uuid, nullable=False)
    expires_at = mapped_column(TIME, nullable=False)
    revoked_at = mapped_column(TIME)
    __table_args__ = (actor_fk(),)


class PasswordCredential(Base):
    __tablename__ = "password_credentials"
    tenant_id = tenant_key(True)
    actor_id = mapped_column(Uuid, primary_key=True)
    password_hash = mapped_column(String(256), nullable=False)
    version = mapped_column(Uuid, nullable=False, default=uuid4)
    __table_args__ = (actor_fk(),)
