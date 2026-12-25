# Phase 8D — local performance comparison

Synthetic SQLite, sequential in-process TestClient; 40 timed requests per workload, 3 warmups, 2,000 history rows per tenant (two tenants). No live LLM, payment or external provider calls.

| Workload | p95 before (ms) | p95 after (ms) | SQL/request before | SQL/request after | Throughput before (req/s) | Throughput after (req/s) |
|---|---:|---:|---:|---:|---:|---:|
| api_key_auth | 3.851 | 3.368 | 3 | 1 | 314.15 | 347.68 |
| jwt_auth | 4.155 | 3.310 | 3 | 1 | 296.34 | 342.68 |
| allowed_read | 12.981 | 9.256 | 16 | 14 | 102.57 | 112.59 |
| denied_read | 10.267 | 11.543 | 14 | 12 | 120.91 | 109.48 |
| idempotent_replay | 8.651 | 9.651 | 12 | 10 | 136.01 | 128.26 |
| overview | 10.016 | 7.315 | 10 | 6 | 114.75 | 163.04 |
| activity_personal | 8.251 | 6.322 | 6 | 3 | 139.86 | 194.50 |
| audit_tenant | 8.748 | 6.006 | 6 | 3 | 130.78 | 192.52 |
| pending_approvals | 5.900 | 5.993 | 5 | 3 | 213.13 | 214.80 |

## Query plans

Representative key-projection timeline queries used temporary sorting before the migration (audit queries also scanned the table). After the indexes, all four queries used the corresponding scoped indexes without temporary sorts. Full endpoint latency includes validation, authentication, transactions and serialization.

## Limitations

One before/after run is descriptive, not a statistical guarantee. Denied reads, replays and empty approval queue reads had higher observed p95 despite lower SQL counts. Indexes add write/storage overhead. SQLite is not PostgreSQL and these measurements exclude network overhead and external providers. PostgreSQL concurrent performance must be measured separately using the isolated-schema runner.
