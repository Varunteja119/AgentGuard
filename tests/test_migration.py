from io import StringIO

from alembic import command
from alembic.config import Config

from app.models import Base


def test_initial_sql():
    output = StringIO()
    config = Config("alembic.ini", output_buffer=output)
    command.upgrade(config, "0001", sql=True)
    sql = output.getvalue()
    for name in set(Base.metadata.tables) - {
        "api_credentials",
        "password_credentials",
        "execution_jobs",
        "agent_traces",
        "tool_receipts",
        "corporate_contacts",
        "corporate_resources",
        "communication_deliveries",
        "finance_beneficiaries",
        "expenses",
        "expense_payments",
    }:
        assert f"CREATE TABLE {name} (" in sql
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE ON audit_logs" in sql
    assert sql.count(" JSONB ") == 3
    assert sql.strip().endswith("COMMIT;")

    rollback = StringIO()
    command.downgrade(
        Config("alembic.ini", output_buffer=rollback), "0001:base", sql=True
    )
    assert "DROP FUNCTION agentguard_reject_audit_change()" in rollback.getvalue()


def test_execution_queue_sql():
    output = StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), "0002:0003", sql=True)
    sql = output.getvalue()
    assert "CREATE TABLE execution_jobs" in sql
    assert "ix_execution_jobs_reservations" in sql


def test_execution_recovery_sql():
    output = StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), "0003:0004", sql=True)
    sql = output.getvalue()
    assert "ADD COLUMN provider_id UUID" in sql
    assert "ADD COLUMN attempt_count INTEGER" in sql
    assert "attempt_count BETWEEN 0 AND 3" in sql


def test_agent_traces_sql():
    output = StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), "0004:0005", sql=True)
    sql = output.getvalue()
    assert "CREATE TABLE agent_traces" in sql
    assert "ix_agent_traces_tenant_request" in sql
    assert (
        "FOREIGN KEY(tenant_id, ledger_request_id, actor_id) REFERENCES action_ledger"
        in sql
    )


def test_ecommerce_sql():
    output = StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), "0005:0006", sql=True)
    sql = output.getvalue()
    assert "CREATE TABLE tool_receipts" in sql
    assert "ADD COLUMN status VARCHAR(16) DEFAULT 'unknown' NOT NULL" in sql
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE ON tool_receipts" in sql


def test_communication_sql():
    output = StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), "0006:0007", sql=True)
    sql = output.getvalue()
    for name in (
        "corporate_contacts",
        "corporate_resources",
        "communication_deliveries",
    ):
        assert f"CREATE TABLE {name}" in sql
    assert "FOREIGN KEY(tenant_id, recipient) REFERENCES corporate_contacts" in sql
    assert "UNIQUE (tenant_id, resource_id, resource_version, recipient)" in sql
    assert "BEFORE UPDATE ON corporate_resources" in sql
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE ON communication_deliveries" in sql


def test_finance_sql():
    output = StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), "0007:0008", sql=True)
    sql = output.getvalue()
    for name in ("finance_beneficiaries", "expenses", "expense_payments"):
        assert f"CREATE TABLE {name}" in sql
    assert "BEFORE UPDATE ON expenses" in sql
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE ON expense_payments" in sql


def test_tool_trace_protocol_sql():
    output = StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), "0008:0009", sql=True)
    sql = output.getvalue()
    assert "ADD COLUMN protocol VARCHAR(2) DEFAULT 'v1' NOT NULL" in sql
    assert "protocol IN ('v1','v2')" in sql


def test_live_audit_trigger():
    import os

    import pytest
    from sqlalchemy.exc import DBAPIError

    from app.database import create_db_engine

    if os.getenv("AGENTGUARD_TEST_POSTGRES") != "1":
        pytest.skip("requires migrated local PostgreSQL")
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            for statement in (
                "DELETE FROM audit_logs WHERE false",
                "UPDATE audit_logs SET reason = reason WHERE false",
            ):
                with pytest.raises(
                    DBAPIError, match="audit_logs is append-only"
                ) as error:
                    conn.exec_driver_sql(statement)
                assert error.value.orig.sqlstate == "42501"
                conn.rollback()
    finally:
        engine.dispose()


def test_policy_history_sql():
    output = StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), "0001:0002", sql=True)
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE ON policy_versions" in output.getvalue()


def test_live_policy_history_trigger():
    import os

    import pytest
    from sqlalchemy.exc import DBAPIError

    from app.database import create_db_engine

    if os.getenv("AGENTGUARD_TEST_POSTGRES") != "1":
        pytest.skip("requires migrated local PostgreSQL")
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            for statement in (
                "DELETE FROM policy_versions WHERE false",
                "UPDATE policy_versions SET version = version WHERE false",
            ):
                with pytest.raises(
                    DBAPIError, match="policy_versions is append-only"
                ) as error:
                    conn.exec_driver_sql(statement)
                assert error.value.orig.sqlstate == "42501"
                conn.rollback()
    finally:
        engine.dispose()
