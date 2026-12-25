"""Tenant-scoped expenses, beneficiaries and immutable simulated payments."""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def created():
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    )


def tenant_fk(table):
    return sa.ForeignKeyConstraint(
        ["tenant_id"], ["tenants.tenant_id"], name=op.f(f"fk_{table}_tenant_id_tenants")
    )


def scoped(table, local, target, remote):
    return sa.ForeignKeyConstraint(
        ["tenant_id", local],
        [f"{target}.tenant_id", f"{target}.{remote}"],
        name=op.f(f"fk_{table}_tenant_id_{local}_{target}"),
    )


def upgrade():
    op.create_table(
        "finance_beneficiaries",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("payee_id", sa.String(128), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        created(),
        sa.PrimaryKeyConstraint(
            "tenant_id", "payee_id", name="pk_finance_beneficiaries"
        ),
        tenant_fk("finance_beneficiaries"),
    )
    op.create_table(
        "expenses",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("expense_id", sa.String(128), nullable=False),
        sa.Column("payee_id", sa.String(128), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.CHAR(3), nullable=False),
        sa.Column("description", sa.String(500), nullable=False),
        sa.Column("submitted_by", sa.Uuid(), nullable=False),
        sa.Column("submission_request_id", sa.String(128), nullable=False),
        sa.Column("approved_by", sa.Uuid()),
        sa.Column("approval_request_id", sa.String(128)),
        sa.Column("status", sa.String(16), nullable=False, server_default="submitted"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        created(),
        sa.PrimaryKeyConstraint("tenant_id", "expense_id", name="pk_expenses"),
        tenant_fk("expenses"),
        scoped("expenses", "payee_id", "finance_beneficiaries", "payee_id"),
        scoped("expenses", "submitted_by", "actors", "actor_id"),
        scoped("expenses", "approved_by", "actors", "actor_id"),
        scoped("expenses", "submission_request_id", "action_ledger", "request_id"),
        scoped("expenses", "approval_request_id", "action_ledger", "request_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "submission_request_id",
            name=op.f("uq_expenses_tenant_id_submission_request_id"),
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "approval_request_id",
            name=op.f("uq_expenses_tenant_id_approval_request_id"),
        ),
        sa.CheckConstraint(
            "amount > 0 AND currency = 'AED'", name=op.f("ck_expenses_payment_fields")
        ),
        sa.CheckConstraint(
            "submitted_by <> approved_by", name=op.f("ck_expenses_independent_approval")
        ),
        sa.CheckConstraint(
            "(status = 'submitted' AND version = 1 AND approved_by IS NULL AND approval_request_id IS NULL) OR (status = 'approved' AND version = 2 AND approved_by IS NOT NULL AND approval_request_id IS NOT NULL) OR (status = 'paid' AND version = 3 AND approved_by IS NOT NULL AND approval_request_id IS NOT NULL)",
            name=op.f("ck_expenses_state_fields"),
        ),
    )
    op.create_table(
        "expense_payments",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("expense_id", sa.String(128), nullable=False),
        sa.Column("request_id", sa.String(128), nullable=False),
        sa.Column("payee_id", sa.String(128), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.CHAR(3), nullable=False),
        sa.Column("reviewed_by", sa.Uuid(), nullable=False),
        created(),
        sa.PrimaryKeyConstraint("tenant_id", "expense_id", name="pk_expense_payments"),
        tenant_fk("expense_payments"),
        scoped("expense_payments", "expense_id", "expenses", "expense_id"),
        scoped("expense_payments", "payee_id", "finance_beneficiaries", "payee_id"),
        scoped("expense_payments", "request_id", "action_ledger", "request_id"),
        scoped("expense_payments", "reviewed_by", "actors", "actor_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "request_id",
            name=op.f("uq_expense_payments_tenant_id_request_id"),
        ),
        sa.CheckConstraint(
            "amount > 0 AND currency = 'AED'",
            name=op.f("ck_expense_payments_payment_fields"),
        ),
    )
    op.execute("""CREATE FUNCTION agentguard_expense_transition() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
      IF ROW(NEW.tenant_id, NEW.expense_id, NEW.payee_id, NEW.amount, NEW.currency, NEW.description, NEW.submitted_by, NEW.submission_request_id)
        IS DISTINCT FROM ROW(OLD.tenant_id, OLD.expense_id, OLD.payee_id, OLD.amount, OLD.currency, OLD.description, OLD.submitted_by, OLD.submission_request_id) THEN
          RAISE EXCEPTION 'expense identity and amount are immutable' USING ERRCODE = '42501';
      END IF;
      IF NOT ((OLD.status = 'submitted' AND NEW.status = 'approved' AND NEW.version = 2) OR
              (OLD.status = 'approved' AND NEW.status = 'paid' AND NEW.version = 3 AND NEW.approved_by = OLD.approved_by AND NEW.approval_request_id = OLD.approval_request_id)) THEN
          RAISE EXCEPTION 'invalid expense transition' USING ERRCODE = '23514';
      END IF;
      RETURN NEW; END; $$""")
    op.execute(
        "CREATE TRIGGER expenses_transition BEFORE UPDATE ON expenses FOR EACH ROW EXECUTE FUNCTION agentguard_expense_transition()"
    )
    op.execute("""CREATE FUNCTION agentguard_reject_finance_history_change() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
      RAISE EXCEPTION 'finance history is append-only' USING ERRCODE = '42501'; END; $$""")
    op.execute(
        "CREATE TRIGGER expenses_no_delete BEFORE DELETE OR TRUNCATE ON expenses FOR EACH STATEMENT EXECUTE FUNCTION agentguard_reject_finance_history_change()"
    )
    op.execute(
        "CREATE TRIGGER expense_payments_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON expense_payments FOR EACH STATEMENT EXECUTE FUNCTION agentguard_reject_finance_history_change()"
    )


def downgrade():
    op.drop_table("expense_payments")
    op.drop_table("expenses")
    op.drop_table("finance_beneficiaries")
    op.execute("DROP FUNCTION agentguard_expense_transition()")
    op.execute("DROP FUNCTION agentguard_reject_finance_history_change()")
