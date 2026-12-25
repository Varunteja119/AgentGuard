"""Repeatable performance benchmark; synthetic state, no LLM/provider traffic."""

import argparse
import hashlib
import json
import math
import platform
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from time import perf_counter
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, insert, select, text
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateSchema, DropSchema

from app.database import create_db_engine, database_url, session_factory
from app.main import create_app
from app.models import ActionLedger, Actor, AuditLog, Base, PolicyVersion
from app.run_domain_smoke import seed
from app.services.auth import issue_api_key, set_password
from app.services.postgres import Identity, payload_digest

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "benchmarks" / "results"
SECRET = "synthetic-performance-signing-secret-" * 2
PASSWORD = "synthetic benchmark password only"


@contextmanager
def isolated_engine(postgres=False, workers=1):
    if not postgres:
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
        )
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql("PRAGMA foreign_keys=ON")
                Base.metadata.create_all(conn)
            yield engine
        finally:
            engine.dispose()
        return
    # Every connection is bound to a unique, freshly migrated schema. Never
    # share the public schema or a single transaction across benchmark threads.
    control = create_db_engine()
    schema = "ag_perf_" + uuid4().hex
    engine = None
    created = False
    try:
        with control.begin() as conn:
            conn.execute(CreateSchema(schema))
        created = True
        engine = create_engine(
            database_url(),
            pool_pre_ping=True,
            pool_size=workers,
            max_overflow=0,
            pool_timeout=15,
            hide_parameters=True,
            connect_args={"connect_timeout": 5, "options": f"-csearch_path={schema}"},
        )
        with engine.begin() as conn:
            if conn.scalar(text("SELECT current_schema()")) != schema:
                raise RuntimeError("benchmark schema isolation failed")
            cfg = Config(str(ROOT / "alembic.ini"))
            cfg.set_main_option("script_location", str(ROOT / "migrations"))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        try:
            if created:
                with control.begin() as conn:
                    conn.execute(DropSchema(schema, cascade=True))
        finally:
            control.dispose()


def provision(sessions, history):
    shops = [seed(sessions), seed(sessions)]
    agent = Identity(shops[0]["support"].tenant_id, uuid4())
    with sessions.begin() as db:
        db.add(
            Actor(
                tenant_id=agent.tenant_id,
                actor_id=agent.actor_id,
                name="Benchmark agent",
                actor_type="agent",
                role="support",
            )
        )
        db.flush()
        api_key = issue_api_key(db, agent)
        for shop in shops:
            for role in ("support", "policy_admin", "approver"):
                set_password(db, shop[role], PASSWORD)
            tenant = shop["support"].tenant_id
            version = db.scalar(
                select(PolicyVersion.policy_version_id).where(
                    PolicyVersion.tenant_id == tenant
                )
            )
            start = datetime(2025, 1, 1, tzinfo=UTC)
            payload = {"tool": "get_order", "order": "missing"}
            hashed = payload_digest(payload)
            # Synthetic historical denials only; no receipt/provider or paid action.
            for offset in range(0, history, 500):
                ledgers, audits = [], []
                for n in range(offset, min(history, offset + 500)):
                    actor = shop["support"] if n % 2 == 0 else shop["finance_submitter"]
                    request_id = f"history-{n:08d}"
                    created = start + timedelta(seconds=n)
                    ledgers.append(
                        {
                            "tenant_id": tenant,
                            "request_id": request_id,
                            "actor_id": actor.actor_id,
                            "tool_name": "get_order",
                            "payload": payload,
                            "payload_hash": hashed,
                            "decision": "deny",
                            "reason": "synthetic historical denial",
                            "execution_status": "not_executed",
                            "policy_version_id": version,
                            "created_at": created,
                            "updated_at": created,
                        }
                    )
                    audits.append(
                        {
                            "tenant_id": tenant,
                            "request_id": request_id,
                            "actor_id": actor.actor_id,
                            "role_snapshot": "support"
                            if n % 2 == 0
                            else "finance_submitter",
                            "event_type": "action_denied",
                            "decision": "deny",
                            "reason": "synthetic historical denial",
                            "policy_version_id": version,
                            "event_metadata": {},
                            "created_at": created,
                        }
                    )
                db.execute(insert(ActionLedger), ledgers)
                db.execute(insert(AuditLog), audits)
    return shops[0], agent, api_key


def percentile(values, q):
    return round(sorted(values)[max(0, math.ceil(len(values) * q) - 1)], 3)


def summarize(latencies, elapsed, statements):
    n = len(latencies)
    return {
        "requests": n,
        "p50_ms": percentile(latencies, 0.50),
        "p95_ms": percentile(latencies, 0.95),
        "p99_ms": percentile(latencies, 0.99),
        "throughput_rps": round(n / elapsed, 2),
        "sql_statements": statements,
        "sql_per_request": round(statements / n, 2),
    }


def plan_queries(engine, who):
    plans = {}
    with engine.connect() as conn:
        for model, key, name in (
            (ActionLedger, ActionLedger.request_id, "activity"),
            (AuditLog, AuditLog.audit_id, "audit"),
        ):
            for personal in (False, True):
                query = select(key).where(model.tenant_id == who.tenant_id)
                if personal:
                    query = query.where(model.actor_id == who.actor_id)
                query = query.order_by(model.created_at.desc(), key.desc()).limit(25)
                sql = str(
                    query.compile(
                        dialect=engine.dialect, compile_kwargs={"literal_binds": True}
                    )
                )
                prefix = (
                    "EXPLAIN (FORMAT JSON) "
                    if engine.dialect.name == "postgresql"
                    else "EXPLAIN QUERY PLAN "
                )
                rows = conn.exec_driver_sql(prefix + sql).all()
                plans[f"{name}_{'personal' if personal else 'tenant'}"] = [
                    list(row) for row in rows
                ]
    return plans


def source_hashes():
    paths = [
        "app/services/auth.py",
        "app/api/dashboard_routes.py",
        "app/models.py",
        "app/services/approvals.py",
        "app/main.py",
    ]
    paths += [
        str(p.relative_to(ROOT)).replace("\\", "/")
        for p in sorted((ROOT / "migrations" / "versions").glob("*.py"))
    ]
    return {
        name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in paths
    }


def run_performance(*, postgres=False, requests=40, history=2000, workers=1):
    if (
        not 1 <= requests <= 500
        or not 0 <= history <= 20000
        or not 1 <= workers <= 8
        or (not postgres and workers != 1)
    ):
        raise ValueError(
            "requests 1-500, history 0-20000, workers 1-8 (SQLite sequential only)"
        )
    with isolated_engine(postgres, workers) as engine:
        sessions = session_factory(engine)
        shop, agent, key = provision(sessions, history)
        with engine.begin() as conn:
            conn.exec_driver_sql("ANALYZE") if not postgres else conn.exec_driver_sql(
                "ANALYZE action_ledger, audit_logs, approvals"
            )
        plans = plan_queries(engine, shop["support"])
        statements = 0
        lock = Lock()

        def count(*args):
            nonlocal statements
            with lock:
                statements += 1

        event.listen(engine, "before_cursor_execute", count)
        try:
            with TestClient(create_app(sessions=sessions, jwt_secret=SECRET)) as api:

                def human(role):
                    i = shop[role]
                    r = api.post(
                        "/auth/login",
                        json={
                            "tenant_id": str(i.tenant_id),
                            "actor_id": str(i.actor_id),
                            "password": PASSWORD,
                        },
                    )
                    if r.status_code != 200:
                        raise RuntimeError("benchmark login failed")
                    return {"Authorization": "Bearer " + r.json()["access_token"]}

                agent_headers = {"Authorization": "Bearer " + key}
                admin, support, reviewer = [
                    human(role) for role in ("policy_admin", "support", "approver")
                ]

                def get(path, headers, check):
                    response = api.get(path, headers=headers)
                    if response.status_code != 200 or not check(response.json()):
                        raise RuntimeError(
                            f"unexpected result for {path}: {response.status_code}"
                        )

                def action(request_id, order, expected):
                    response = api.post(
                        "/v2/actions",
                        headers=agent_headers | {"Idempotency-Key": request_id},
                        json={"tool": "get_order", "arguments": {"order": order}},
                    )
                    body = response.json()
                    if (
                        response.status_code != 200
                        or body.get("decision") != expected
                        or body.get("trace_recording_status") != "recorded"
                    ):
                        raise RuntimeError(
                            f"unexpected {expected} action: {response.status_code}"
                        )
                    if (
                        expected in ("allow", "replay")
                        and body.get("execution_status") != "succeeded"
                    ):
                        raise RuntimeError("expected successful read execution")

                action("perf-replay", "A", "allow")
                workloads = {
                    "api_key_auth": lambda i: get(
                        "/auth/me",
                        agent_headers,
                        lambda b: (
                            b["method"] == "api_key"
                            and b["actor_id"] == str(agent.actor_id)
                        ),
                    ),
                    "jwt_auth": lambda i: get(
                        "/auth/me",
                        admin,
                        lambda b: b["method"] == "jwt" and b["role"] == "policy_admin",
                    ),
                    "allowed_read": lambda i: action(f"perf-allow-{i}", "A", "allow"),
                    "denied_read": lambda i: action(
                        f"perf-deny-{i}", "missing", "deny"
                    ),
                    "idempotent_replay": lambda i: action("perf-replay", "A", "replay"),
                    "overview": lambda i: get(
                        "/v2/dashboard/overview",
                        admin,
                        lambda b: (
                            b["scope"] == "tenant" and b["total_requests"] >= history
                        ),
                    ),
                    "activity_personal": lambda i: get(
                        "/v2/dashboard/activity",
                        support,
                        lambda b: (
                            "items" in b
                            and all(
                                r["actor_id"] == str(shop["support"].actor_id)
                                for r in b["items"]
                            )
                        ),
                    ),
                    "audit_tenant": lambda i: get(
                        "/v2/dashboard/audit", admin, lambda b: "items" in b
                    ),
                    "pending_approvals": lambda i: get(
                        "/v2/dashboard/approvals/pending",
                        reviewer,
                        lambda b: b["items"] == [],
                    ),
                }
                results = {}
                for name, operation in workloads.items():
                    for i in range(-3, 0):
                        operation(i)
                    before = statements

                    def timed(i, operation=operation):
                        start = perf_counter()
                        operation(i)
                        return (perf_counter() - start) * 1000

                    start = perf_counter()
                    if workers == 1:
                        latencies = [timed(i) for i in range(requests)]
                    else:
                        # Multiple independent requests share a pool, not a DB session.
                        with ThreadPoolExecutor(max_workers=workers) as pool:
                            latencies = list(pool.map(timed, range(requests)))
                    results[name] = summarize(
                        latencies, perf_counter() - start, statements - before
                    )
                # Replay remains one unique persisted ledger, not N duplicate effects.
                with sessions() as db:
                    row = db.get(ActionLedger, (agent.tenant_id, "perf-replay"))
                    if row is None or row.decision != "allow":
                        raise RuntimeError("replay invariant failed")
        finally:
            event.remove(engine, "before_cursor_execute", count)
    return {
        "schema_version": 1,
        "mode": "postgresql" if postgres else "sqlite",
        "workers": workers,
        "requests_per_workload": requests,
        "history_rows_per_tenant": history,
        "warmup_per_workload": 3,
        "environment": {"python": platform.python_version(), "os": platform.system()},
        "source_sha256": source_hashes(),
        "workloads": results,
        "query_plans": plans,
        "passed": True,
    }


def compare(before, after):
    fields = (
        "mode",
        "workers",
        "requests_per_workload",
        "history_rows_per_tenant",
        "warmup_per_workload",
    )
    if any(before.get(f) != after.get(f) for f in fields) or set(
        before["workloads"]
    ) != set(after["workloads"]):
        raise ValueError("benchmark settings differ; comparison unavailable")
    return {
        name: {
            "p95_before_ms": old["p95_ms"],
            "p95_after_ms": after["workloads"][name]["p95_ms"],
            "sql_before": old["sql_per_request"],
            "sql_after": after["workloads"][name]["sql_per_request"],
        }
        for name, old in before["workloads"].items()
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres", action="store_true")
    parser.add_argument("--requests", type=int, default=40)
    parser.add_argument("--history", type=int, default=2000)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument(
        "--label", choices=("baseline", "optimized", "run"), default="run"
    )
    args = parser.parse_args()
    report = run_performance(
        postgres=args.postgres,
        requests=args.requests,
        history=args.history,
        workers=args.workers,
    )
    RESULTS.mkdir(exist_ok=True, parents=True)
    path = RESULTS / f"performance_{report['mode']}_{args.label}.json"
    if args.label == "baseline" and path.exists():
        parser.error("baseline already exists; do not overwrite historical evidence")
    if args.label == "optimized":
        baseline = RESULTS / f"performance_{report['mode']}_baseline.json"
        if baseline.exists():
            try:
                report["comparison"] = compare(
                    json.loads(baseline.read_text(encoding="utf-8")), report
                )
            except ValueError:
                report["comparison_note"] = "Baseline settings differ; no comparison."
    path.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "report": str(path),
                "workloads": report["workloads"],
                "comparison": report.get("comparison"),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
