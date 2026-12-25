"""Tenant corporate contacts, resources and local delivery records."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "corporate_contacts",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("address", sa.String(254), nullable=False),
        sa.Column("is_internal", sa.Boolean(), nullable=False),
        sa.Column("role", sa.String(64)),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("tenant_id", "address", name="pk_corporate_contacts"),
        sa.CheckConstraint(
            "NOT is_internal OR role IS NOT NULL",
            name=op.f("ck_corporate_contacts_internal_role"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.tenant_id"],
            name="fk_corporate_contacts_tenant_id_tenants",
        ),
    )
    op.create_table(
        "corporate_resources",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("resource_id", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("classification", sa.String(16), nullable=False),
        sa.Column("allowed_roles", postgresql.JSONB(), nullable=False),
        sa.Column("content", postgresql.JSONB(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id", "resource_id", name="pk_corporate_resources"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.tenant_id"],
            name="fk_corporate_resources_tenant_id_tenants",
        ),
        sa.CheckConstraint(
            "kind IN ('document','dataset')", name=op.f("ck_corporate_resources_kind")
        ),
        sa.CheckConstraint(
            "classification IN ('internal','restricted')",
            name=op.f("ck_corporate_resources_classification"),
        ),
        sa.CheckConstraint(
            "version > 0", name=op.f("ck_corporate_resources_positive_version")
        ),
    )
    op.create_table(
        "communication_deliveries",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("recipient", sa.String(254), nullable=False),
        sa.Column("resource_id", sa.String(128)),
        sa.Column("resource_version", sa.Integer()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id", "request_id", name="pk_communication_deliveries"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.tenant_id"],
            name="fk_communication_deliveries_tenant_id_tenants",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "request_id"],
            ["action_ledger.tenant_id", "action_ledger.request_id"],
            name=op.f("fk_communication_deliveries_tenant_id_request_id_action_ledger"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "recipient"],
            ["corporate_contacts.tenant_id", "corporate_contacts.address"],
            name=op.f(
                "fk_communication_deliveries_tenant_id_recipient_corporate_contacts"
            ),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "resource_id"],
            ["corporate_resources.tenant_id", "corporate_resources.resource_id"],
            name=op.f(
                "fk_communication_deliveries_tenant_id_resource_id_corporate_resources"
            ),
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "resource_id",
            "resource_version",
            "recipient",
            name=op.f(
                "uq_communication_deliveries_tenant_id_resource_id_resource_version_recipient"
            ),
        ),
        sa.CheckConstraint(
            "(kind = 'email' AND resource_id IS NULL AND resource_version IS NULL) OR (kind = 'share' AND resource_id IS NOT NULL AND resource_version IS NOT NULL AND resource_version > 0)",
            name=op.f("ck_communication_deliveries_delivery_fields"),
        ),
    )
    # Trusted backend updates must invalidate approvals even if the caller
    # forgets to increment the resource version explicitly.
    op.execute("""CREATE FUNCTION agentguard_resource_version() RETURNS trigger
    LANGUAGE plpgsql AS $$ BEGIN
      IF NEW.content IS DISTINCT FROM OLD.content OR
         NEW.allowed_roles IS DISTINCT FROM OLD.allowed_roles OR
         NEW.classification IS DISTINCT FROM OLD.classification OR
         NEW.is_active IS DISTINCT FROM OLD.is_active OR
         NEW.kind IS DISTINCT FROM OLD.kind THEN
        NEW.version := OLD.version + 1;
      ELSIF NEW.version < OLD.version THEN
        RAISE EXCEPTION 'resource version cannot decrease' USING ERRCODE = '23514';
      END IF;
      RETURN NEW;
    END; $$""")
    op.execute(
        "CREATE TRIGGER corporate_resource_version BEFORE UPDATE ON corporate_resources FOR EACH ROW EXECUTE FUNCTION agentguard_resource_version()"
    )
    op.execute("""CREATE FUNCTION agentguard_reject_delivery_change() RETURNS trigger
    LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'communication_deliveries is append-only' USING ERRCODE = '42501'; END; $$""")
    op.execute(
        "CREATE TRIGGER communication_deliveries_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON communication_deliveries FOR EACH STATEMENT EXECUTE FUNCTION agentguard_reject_delivery_change()"
    )


def downgrade():
    op.drop_table("communication_deliveries")
    op.execute("DROP FUNCTION agentguard_reject_delivery_change()")
    op.drop_table("corporate_resources")
    op.execute("DROP FUNCTION agentguard_resource_version()")
    op.drop_table("corporate_contacts")
