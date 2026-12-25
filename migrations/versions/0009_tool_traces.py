"""Identify v1 and v2 trace protocols without changing historical payloads."""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "agent_traces",
        sa.Column("protocol", sa.String(2), nullable=False, server_default="v1"),
    )
    op.create_check_constraint(
        op.f("ck_agent_traces_protocol"), "agent_traces", "protocol IN ('v1','v2')"
    )


def downgrade():
    # v2 records are intentionally not silently reclassified as v1.
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM agent_traces WHERE protocol = 'v2') THEN RAISE EXCEPTION 'v2 traces exist; downgrade would lose protocol information'; END IF; END; $$"
    )
    op.drop_constraint(op.f("ck_agent_traces_protocol"), "agent_traces", type_="check")
    op.drop_column("agent_traces", "protocol")
