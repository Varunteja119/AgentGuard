"""Centralized tenant-scoped agent action traces."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "agent_traces",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("trace_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(128), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(32), server_default="prepared", nullable=False),
        sa.Column("result", postgresql.JSONB(none_as_null=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("ledger_request_id", sa.String(128)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("tenant_id", "trace_id", name="pk_agent_traces"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.tenant_id"],
            name="fk_agent_traces_tenant_id_tenants",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "actor_id"],
            ["actors.tenant_id", "actors.actor_id"],
            name="fk_agent_traces_tenant_id_actor_id_actors",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "ledger_request_id", "actor_id"],
            [
                "action_ledger.tenant_id",
                "action_ledger.request_id",
                "action_ledger.actor_id",
            ],
            name=op.f(
                "fk_agent_traces_tenant_id_ledger_request_id_actor_id_action_ledger"
            ),
        ),
        sa.CheckConstraint(
            "status IN ('prepared','gateway_result','gateway_unconfirmed')",
            name=op.f("ck_agent_traces_status"),
        ),
        sa.CheckConstraint(
            "(status = 'prepared' AND completed_at IS NULL AND result IS NULL AND ledger_request_id IS NULL) OR "
            "(status = 'gateway_result' AND completed_at IS NOT NULL AND result IS NOT NULL) OR "
            "(status = 'gateway_unconfirmed' AND completed_at IS NOT NULL AND result IS NULL)",
            name=op.f("ck_agent_traces_outcome_fields"),
        ),
        sa.CheckConstraint(
            "ledger_request_id IS NULL OR ledger_request_id = request_id",
            name=op.f("ck_agent_traces_ledger_request"),
        ),
    )
    op.create_index(
        "ix_agent_traces_tenant_request",
        "agent_traces",
        ["tenant_id", "request_id", "created_at"],
    )
    op.create_index(
        "ix_agent_traces_tenant_actor",
        "agent_traces",
        ["tenant_id", "actor_id", "created_at"],
    )


def downgrade():
    op.drop_table("agent_traces")
