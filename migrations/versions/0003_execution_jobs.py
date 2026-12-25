"""Durable tenant-scoped refund execution jobs."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "execution_jobs",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(128), nullable=False),
        sa.Column("order_id", sa.String(128), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(32), server_default="pending", nullable=False),
        sa.Column("claim_token", sa.Uuid()),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("provider_reference", sa.Uuid()),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("tenant_id", "request_id", name="pk_execution_jobs"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.tenant_id"],
            name="fk_execution_jobs_tenant_id_tenants",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "request_id"],
            ["action_ledger.tenant_id", "action_ledger.request_id"],
            name="fk_execution_jobs_tenant_id_request_id_action_ledger",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "order_id"],
            ["orders.tenant_id", "orders.order_id"],
            name="fk_execution_jobs_tenant_id_order_id_orders",
        ),
        sa.CheckConstraint(
            "amount > 0", name=op.f("ck_execution_jobs_positive_amount")
        ),
        sa.CheckConstraint(
            "status IN ('pending','executing','succeeded','failed','uncertain')",
            name=op.f("ck_execution_jobs_status"),
        ),
        sa.CheckConstraint(
            "(status = 'pending' AND claim_token IS NULL AND claimed_at IS NULL) OR (status <> 'pending' AND claim_token IS NOT NULL AND claimed_at IS NOT NULL)",
            name=op.f("ck_execution_jobs_claim_fields"),
        ),
        sa.CheckConstraint(
            "(status <> 'succeeded' OR provider_reference IS NOT NULL) AND (status NOT IN ('pending','executing','uncertain') OR provider_reference IS NULL)",
            name=op.f("ck_execution_jobs_receipt_fields"),
        ),
    )
    op.create_index(
        "ix_execution_jobs_queue", "execution_jobs", ["status", "created_at"]
    )
    op.create_index(
        "ix_execution_jobs_reservations",
        "execution_jobs",
        ["tenant_id", "order_id", "status"],
    )


def downgrade():
    op.drop_table("execution_jobs")
