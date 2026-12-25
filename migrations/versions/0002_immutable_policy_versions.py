"""Protect stored policy history against updates and deletions."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE FUNCTION agentguard_reject_policy_change() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'policy_versions is append-only' USING ERRCODE = '42501';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER policy_versions_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON policy_versions
        FOR EACH STATEMENT EXECUTE FUNCTION agentguard_reject_policy_change()
    """)
    op.execute("REVOKE UPDATE, DELETE, TRUNCATE ON policy_versions FROM PUBLIC")


def downgrade():
    op.execute("DROP TRIGGER policy_versions_append_only ON policy_versions")
    op.execute("DROP FUNCTION agentguard_reject_policy_change()")
