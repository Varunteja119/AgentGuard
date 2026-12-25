"""Tenant-scoped dashboard timelines and approval indexes."""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

INDEXES = (
    (
        "ix_action_ledger_tenant_created_request",
        "action_ledger",
        ["tenant_id", "created_at", "request_id"],
    ),
    (
        "ix_action_ledger_tenant_actor_created_request",
        "action_ledger",
        ["tenant_id", "actor_id", "created_at", "request_id"],
    ),
    (
        "ix_audit_logs_tenant_created_audit",
        "audit_logs",
        ["tenant_id", "created_at", "audit_id"],
    ),
    (
        "ix_audit_logs_tenant_actor_created_audit",
        "audit_logs",
        ["tenant_id", "actor_id", "created_at", "audit_id"],
    ),
    (
        "ix_approvals_tenant_status_expiry",
        "approvals",
        ["tenant_id", "status", "expires_at"],
    ),
    (
        "ix_approvals_tenant_requester_created",
        "approvals",
        ["tenant_id", "requested_by", "created_at", "approval_id"],
    ),
)


def upgrade():
    for name, table, columns in INDEXES:
        op.create_index(name, table, columns)


def downgrade():
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
