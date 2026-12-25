"""Fulfillment state and immutable local tool receipts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "orders",
        sa.Column("status", sa.String(16), nullable=False, server_default="unknown"),
    )
    op.add_column(
        "orders", sa.Column("version", sa.Integer(), nullable=False, server_default="1")
    )
    op.add_column("orders", sa.Column("shipping_address", sa.String(500)))
    op.create_check_constraint(
        op.f("ck_orders_status"),
        "orders",
        "status IN ('unknown','processing','shipped','delivered','cancelled')",
    )
    op.create_check_constraint(
        op.f("ck_orders_positive_version"), "orders", "version > 0"
    )
    op.create_table(
        "tool_receipts",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(128), nullable=False),
        sa.Column("result", postgresql.JSONB(), nullable=False),
        sa.Column("result_hash", sa.String(64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("tenant_id", "request_id", name="pk_tool_receipts"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.tenant_id"],
            name="fk_tool_receipts_tenant_id_tenants",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "request_id"],
            ["action_ledger.tenant_id", "action_ledger.request_id"],
            name=op.f("fk_tool_receipts_tenant_id_request_id_action_ledger"),
        ),
    )
    op.execute("""CREATE FUNCTION agentguard_reject_receipt_change() RETURNS trigger
    LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'tool_receipts is append-only' USING ERRCODE = '42501'; END; $$""")
    op.execute(
        "CREATE TRIGGER tool_receipts_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON tool_receipts FOR EACH STATEMENT EXECUTE FUNCTION agentguard_reject_receipt_change()"
    )


def downgrade():
    op.drop_table("tool_receipts")
    op.execute("DROP FUNCTION agentguard_reject_receipt_change()")
    op.drop_constraint(op.f("ck_orders_positive_version"), "orders", type_="check")
    op.drop_constraint(op.f("ck_orders_status"), "orders", type_="check")
    op.drop_column("orders", "shipping_address")
    op.drop_column("orders", "version")
    op.drop_column("orders", "status")
