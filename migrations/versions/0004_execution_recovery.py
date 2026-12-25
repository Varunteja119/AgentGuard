"""Bind execution attempts to a stable provider and bound retries."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("execution_jobs", sa.Column("provider_id", sa.Uuid()))
    op.add_column(
        "execution_jobs",
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
    )
    # Historical non-pending jobs lack a trustworthy provider identity. Do not
    # guess their identity; reserve uncertain ones until manually investigated.
    op.execute("UPDATE execution_jobs SET attempt_count = 1 WHERE status <> 'pending'")
    op.create_check_constraint(
        op.f("ck_execution_jobs_attempt_count"),
        "execution_jobs",
        "attempt_count BETWEEN 0 AND 3",
    )
    op.create_unique_constraint(
        op.f("uq_execution_jobs_provider_id_provider_reference"),
        "execution_jobs",
        ["provider_id", "provider_reference"],
    )


def downgrade():
    op.drop_constraint(
        op.f("uq_execution_jobs_provider_id_provider_reference"),
        "execution_jobs",
        type_="unique",
    )
    op.drop_constraint(
        op.f("ck_execution_jobs_attempt_count"), "execution_jobs", type_="check"
    )
    op.drop_column("execution_jobs", "attempt_count")
    op.drop_column("execution_jobs", "provider_id")
