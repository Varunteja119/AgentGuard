import os
from io import StringIO

import pytest
from alembic import command
from alembic.config import Config

from app.models import Base
from app.run_performance import compare, percentile, run_performance

INDEXES = {
    "ix_action_ledger_tenant_created_request",
    "ix_action_ledger_tenant_actor_created_request",
    "ix_audit_logs_tenant_created_audit",
    "ix_audit_logs_tenant_actor_created_audit",
    "ix_approvals_tenant_status_expiry",
    "ix_approvals_tenant_requester_created",
}


def test_index_migration_matches_models():
    metadata = {
        index.name for table in Base.metadata.tables.values() for index in table.indexes
    }
    assert INDEXES <= metadata
    upgrade = StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=upgrade), "0010:0011", sql=True)
    downgrade = StringIO()
    command.downgrade(
        Config("alembic.ini", output_buffer=downgrade), "0011:0010", sql=True
    )
    for name in INDEXES:
        assert f"CREATE INDEX {name} " in upgrade.getvalue()
        assert f"DROP INDEX {name}" in downgrade.getvalue()


def test_performance_smoke_query_budgets():
    report = run_performance(requests=2, history=20)
    assert report["passed"] and len(report["workloads"]) == 9
    assert report["workloads"]["api_key_auth"]["sql_per_request"] == 1
    assert report["workloads"]["jwt_auth"]["sql_per_request"] == 1
    assert report["workloads"]["overview"]["sql_per_request"] == 6
    assert report["workloads"]["activity_personal"]["sql_per_request"] == 3
    assert report["workloads"]["audit_tenant"]["sql_per_request"] == 3
    for data in report["workloads"].values():
        assert data["requests"] == 2 and data["p99_ms"] >= data["p50_ms"] > 0
        assert data["throughput_rps"] > 0


def test_percentile_and_comparison():
    assert percentile([10, 1, 4, 5], 0.5) == 4
    assert percentile([10, 1, 4, 5], 0.95) == 10
    sample = {
        "mode": "sqlite",
        "workers": 1,
        "requests_per_workload": 2,
        "history_rows_per_tenant": 20,
        "warmup_per_workload": 3,
        "workloads": {"a": {"p95_ms": 10, "sql_per_request": 3}},
    }
    after = sample | {"workloads": {"a": {"p95_ms": 5, "sql_per_request": 1}}}
    assert compare(sample, after)["a"] == {
        "p95_before_ms": 10,
        "p95_after_ms": 5,
        "sql_before": 3,
        "sql_after": 1,
    }
    with pytest.raises(ValueError, match="settings differ"):
        compare(sample, after | {"workers": 2})


@pytest.mark.parametrize(
    "options",
    [
        {"workers": 2},
        {"requests": 0},
        {"history": 20001},
        {"postgres": True, "workers": 9},
    ],
)
def test_reject_unbounded_or_invalid_workload(options):
    with pytest.raises(ValueError):
        run_performance(**options)


def test_live_postgres_performance_smoke():
    if os.getenv("AGENTGUARD_TEST_POSTGRES") != "1":
        pytest.skip("requires local PostgreSQL schema creation privileges")
    report = run_performance(postgres=True, requests=3, history=20, workers=2)
    assert (
        report["passed"] and report["mode"] == "postgresql" and report["workers"] == 2
    )
    assert report["workloads"]["api_key_auth"]["sql_per_request"] == 1
    assert report["workloads"]["overview"]["sql_per_request"] == 6
