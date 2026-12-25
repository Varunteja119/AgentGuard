# AgentGuard

A local permission gateway for agent tool calls. Run from this folder with Python 3.10+.

```powershell
python demo.py
python -m unittest -v
```

The demo starts fresh in memory. Order A belongs to shop and was paid AED 300.
Order B belongs to another tenant. Amounts use integer fils (100 fils = AED 1).

The host supplies tenant, actor, role and a stable request ID. The agent proposes
only the tool, order and amount. A support agent can refund up to AED 100
cumulatively per order. Higher totals require review. A review decision leaves
the refund unexecuted. Requests above the payment amount are denied.

SQLite serializes the check and simulated refund in one transaction. The ledger
stores each original decision. Repeating the same request returns its prior
result. Changing its arguments or role under the same key causes a conflict.
The audit table records decisions and retries. Pass a local database filename
to connect() for persistence across runs.

This prototype assumes a trusted host and exclusive gateway access to the database.
It has no authentication, reviewer interface, LLM or external payment integration.
The transaction covers local writes only. A real provider would need separate
handling for timeouts and uncertain outcomes.

## Phase 2E local API

Use Python 3.12. On a fresh checkout with PyPI access run `uv sync`.
Complete the database setup below first. From the project root in PowerShell run

```powershell
.\.venv\Scripts\python -m pytest -q
.\.venv\Scripts\ruff check app tests
uv run python -m app.seed_demo
uv run python -m uvicorn app.main:app --host 127.0.0.1
```

Open http://127.0.0.1:8000/docs or GET /health. In another terminal try

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/actions -Headers @{'Idempotency-Key'='demo-1'} -ContentType application/json -Body '{"tool":"refund","order":"A","amount":7500}'
```

Use only on a trusted local machine. Every caller acts as sam (support, shop).
The host supplies a unique Idempotency-Key per action and reuses it on retries.
The agent supplies only the JSON body. PostgreSQL stores the API data. The seed command preserves existing records.
HTTP 200 carries a decision and reason. Only allow creates a simulated refund.
Review leaves it pending without execution. Deny blocks it. Replay returns
the prior result in reason. HTTP 422 rejects invalid inputs before audit logging.

## Phase 3A policy configuration

`policies/shop.yaml` shows the validated refund policy format (integer AED fils).
`app.services.policy_loader.load_policy` rejects malformed, ambiguous, oversized,
or unsupported configuration. A zero automatic limit requires review for every
otherwise eligible refund; approval above the limit cannot be disabled.

## Phase 3B tenant policy publication

Run `uv run alembic upgrade head`, then `uv run python -m app.seed_demo`.
The demo creates a separate human policy administrator and activates version 1
only when no policy history exists. Existing versions are not overwritten.

To publish a new policy locally, copy the example to a new file, increment its
version by one, change the rules, and run:

```powershell
uv run python -m app.publish_policy policies/shop-v2.yaml --tenant-id 00000000-0000-0000-0000-000000000065 --actor-id 00000000-0000-0000-0000-000000000067
```

Publication requires an active human `policy_admin` in the target tenant. The
highest activated version is active; duplicate identical current publications
are idempotent. Changed or out-of-order versions are rejected. A policy and its
activation audit event commit together, and PostgreSQL blocks policy updates,
deletions and truncation. Owners and superusers can disable the trigger. The CLI
assumes a trusted local operator and is not an authentication mechanism.

## Phase 3C deterministic policy engine

`app.services.policy_engine.evaluate_refund` takes the trusted actor, scoped
active policy, and order snapshot (integer AED fils). It returns allow, deny, or
review without database writes or LLM calls. Payment balance, tenant ownership,
active identity, supported currency, and separation of policy administrators
from refund execution cannot be overridden by the YAML limit. Missing or invalid
policies fail closed.

## Phase 3D gateway integration

The PostgreSQL gateway now resolves each tenant's active policy while holding
the existing shared tenant lock. It stores the applied policy version in the
action ledger and audit log. Identical retries replay the original decision
without executing again, but require current role authorization; retry audits
also identify the current authorization policy. Legacy ledger entries retain
their original NULL policy reference. Missing or invalid policies deny execution.
The separate historical SQLite prototype still uses its original hardcoded rules.

## Phase 3E security and regression checks

Use canonical decimal integer amounts and lowercase `true`/`false` in YAML.
Explicit tags, aliases, duplicate keys, alternative numeric forms and oversized
policies are rejected. HTTP and direct PostgreSQL gateway calls reject malformed
identifiers, oversized amounts and invalid request IDs before writing a ledger.
Retries require both the original payload and its hash to match.

Run the complete suite with the migrated PostgreSQL database healthy:

```powershell
$env:AGENTGUARD_TEST_POSTGRES="1"
uv run pytest -q --tb=short
uv run ruff check app tests migrations
```

Scope: trusted-host identity, simulated refunds, and pending approval creation.
Approval execution must recheck the current refundable balance in Phase 4.
Authentication and external refund provider integration are not implemented.

## Phase 4A approval lifecycle foundation

`app.services.approvals.list_pending_approvals` lists unexpired pending requests
for an active human `approver` in the same tenant, excluding their own requests.
The queue is not a guarantee that a refund can still be executed. An explicit
`expire_approval` operation locks the approval and ledger, checks the deadline,
and atomically records expiry, execution status and audit. Repeated calls on
terminal states do not mutate them. Approval is not executable in this phase;
overdue requests are excluded from the queue even before expiry is persisted.
The `approver` role cannot initiate refunds even if a policy lists it.
Run `uv run python -m app.seed_demo` to provision the separate demo approver.
These are trusted-host service functions, not authenticated public endpoints.

## Phase 4B approval execution

`approve_approval(sessions, identity, approval_id, expected_payload_hash=...)`
requires the hash returned to the reviewer in the pending queue. It validates
the original refund, locks the review and ledger, then rechecks requester
authorization, active tenant policy and current order balance using the same
order lock as automatic refunds. Human approval overrides only the automatic
limit, not a denial. Expiry is checked again after lock waits. Approval, local
refund, execution status and audit commit together; retries cannot create a
second refund. The ledger retains its original decision and policy reference;
execution audit records the current policy. Blocked rechecks leave the request
pending, record a denial audit and do not execute it. This still simulates
refunds locally, with no external payment provider or public approval endpoint.

## Phase 4C local approval interface

The trusted local operator CLI accepts a tenant and actor ID; these are **not
credentials**. Never expose the CLI or its database credentials to an agent or
untrusted caller. The service authorizes every actor against the database.

```powershell
$tenant = '00000000-0000-0000-0000-000000000065'
$reviewer = '00000000-0000-0000-0000-000000000068'
$requester = '00000000-0000-0000-0000-000000000066'
uv run python -m app.review_approvals --tenant-id $tenant --actor-id $reviewer pending
uv run python -m app.review_approvals --tenant-id $tenant --actor-id $requester mine
```

Use the `approval_id` and `payload_hash` returned in the queue as `$id` and
`$hash`. For a pending request, perform **one** of these operations:

```powershell
uv run python -m app.review_approvals --tenant-id $tenant --actor-id $reviewer approve $id --payload-hash $hash --comments 'Verified refund'
uv run python -m app.review_approvals --tenant-id $tenant --actor-id $reviewer reject $id --payload-hash $hash --reason 'Refund not justified'
uv run python -m app.review_approvals --tenant-id $tenant --actor-id $requester cancel $id --reason 'No longer needed'
```

The original requester may cancel only their own request, even if their role
has changed. Rejection requires an independent active human approver. Both
require a nonblank reason, are terminal, and record actor, reason and status
in the same transaction as the ledger. An overdue pending request transitions
to expired rather than rejected or cancelled; `expire $id` is also available
to a reviewer. Retries return the actual recorded status without a second
transition. CLI commands return nonzero if the requested state was not reached.

## Phase 4D hardening and concurrency regression tests

The tenant-wide idempotency key still identifies a single immutable request,
but only the original actor can replay it. Another actor receives a conflict,
even with the same payload. PostgreSQL action responses now include
`execution_status`, and reviewed requests include `approval_id` and
`approval_status`. A retry preserves the historical policy decision and reason
while reporting the current persisted execution/approval snapshot. The
gateway reads all three records in one statement and fails closed if the
ledger, approval and refund disagree. Overdue pending approvals remain pending
in storage until the expiry transition is processed.

The expanded regression suite checks both orders of competing terminal
transitions, concurrent balance updates, policy publication and identity
deactivation, cross-actor and cross-tenant isolation, and independent orders.
Successful approval audits also snapshot reviewer comments and requester role.
No new database migration is needed. These controls assume trusted-host
identities and exclusive gateway access to the database; they do not authenticate
public callers, prevent privileged direct database edits, or execute external
payments.

## Phase 5A payment provider boundary

`app.services.payment_provider` defines a refund submission and lookup interface.
The mock provider stores separate, tenant-scoped receipts and returns the same
receipt for an identical retry; changing the request under the same key causes
a conflict. Its fault modes include rejection and timeouts before or after
execution. The caller sees the same timeout in both cases and must check the
provider's records rather than assume the refund failed. Mock state is in memory
only; lookup returning nothing is authoritative only for this simulator. No real
payment is made, and the existing gateway/approval execution is unchanged.

## Phase 5B durable execution queue

Run `uv run alembic upgrade head` before using the updated gateway. Revision
0003 adds `execution_jobs`. Opt in to queued execution in the trusted host:

```powershell
$env:AGENTGUARD_QUEUE_EXECUTION="1"
uv run python -m uvicorn app.main:app --host 127.0.0.1
```

Use the same environment setting (or `approve --queued`) for the review CLI.
In another terminal, `uv run python -m app.run_execution` drains queued work
with the mock provider. An allow or human approval reserves the
amount atomically with its ledger entry; pending, executing and uncertain
jobs count toward the order's balance and policy limit. The worker claims
one eligible job in creation order using PostgreSQL row locking, rechecks
authorization, calls the provider outside the database transaction and records
the receipt, ledger, refund and audit together. Different workers cannot
execute separate jobs for the same order simultaneously. A valid rejection
releases the reservation; an unknown outcome retains it. Executing jobs are
not automatically reclaimed. Phase 5C adds recovery and reconciliation.
Local simulation remains the default for compatibility. Do not use the mock
for real payments.

## Phase 5C safe recovery and reconciliation

Revision 0004 adds a provider identity and durable attempt counter. The worker
CLI now uses a separate SQLite simulator at `mock-provider.sqlite3`, preserving
receipts and idempotency across restarts. Do not delete, reset or restore an old
copy of this provider database while outstanding claims exist. Earlier 5B claims
without a recorded provider identity cannot be automatically reconciled.

An uncertain job can be checked immediately; an executing job can be checked
after its claim is at least ten minutes old. The trusted operator runs:

```powershell
uv run python -m app.run_execution reconcile --tenant-id $tenant --request-id $requestId
```

A matching succeeded/rejected receipt settles the job without another provider
submission. A missing, invalid or unavailable receipt retains the reservation.
Only after a successful lookup returns no receipt may the operator explicitly
add `--retry-if-missing`, and only a provider with known same-key idempotency
can receive the retry. Retries recheck current identity, policy and funds and
are capped at three submissions total. A blocked retry remains uncertain.
Recovery claims fence older workers; verification and retries are audited.
Do not expose these local commands or this simulated provider to untrusted users.

## Phase 5D failure and concurrency hardening

New execution claims require an explicit provider identity. A provider identity
change during a call is treated as an unknown result. Replay validates attempt
metadata as well as the ledger, refund and approval snapshot. Provider receipt
references are assigned under a PostgreSQL advisory transaction lock and a
unique constraint, including across tenants; conflicting receipts never confirm
a second refund. Tests inject failures during enqueue and after the independent
provider commits, stale worker completion, invalid receipts, provider replacement,
policy changes, tenant isolation, and concurrent receipt assignment. A blocked
retry or uncertain job retains its reservation until reliably settled. Authorization is
rechecked before a new provider submission; it cannot undo an external operation
already sent. No real payment provider, public authentication or new migration is
introduced in this phase.

## Phase 6A trusted-host Python SDK

The SDK accepts only an action proposal (tool, order and integer fils). The
trusted host prepares it once, generating a unique idempotency key, and submits
the immutable request through the local HTTP gateway. For example, after
starting the local API:

```python
from app.sdk import AgentGuardClient, GatewayCallError

client = AgentGuardClient()
prepared = client.prepare_action({"tool": "refund", "order": "A", "amount": 5000})
try:
    result = client.submit(prepared)
    print(result.decision, result.execution_status)
except GatewayCallError:
    # Preserve prepared and its key; the outcome is not confirmed.
    pass
```

Submit the same prepared request if a retry is appropriate; never prepare a
new key to retry an uncertain action. The SDK does not automatically retry or
interpret an allow/replay decision as a completed refund. The gateway provides
the trusted identity and makes the authorization decision. No agent receives
database/provider access or controls identity, policy or request keys. The
default direct HTTP transport is loopback-only and does not follow redirects.
This is a trusted-local-host SDK, not public authentication or LLM integration.

## Phase 6B model-independent native tool calling

With the trusted local API running, set your own `GROQ_API_KEY` environment
variable and run a synthetic demo request (do not submit customer data):

```powershell
uv run python -m app.run_agent --intent exact --authorize-tool issue_refund --authorize-arguments '{"order":"A","amount":5000}' --request-id demo-grant-1 "Refund AED 50 for order A"
```

Groq's `openai/gpt-oss-20b` is the default model. The host supplies the tool
schema and accepts only one complete native `refund` call with valid order
and integer fils; free text, unknown tools, malformed or multiple calls never
execute. The host creates the SDK request key (or accepts an explicit trusted
`--request-id`) and receives the gateway's actual result. A gateway timeout
returns the prepared request for same-key recovery, not a success claim or a
new submission. Do not rerun the model to retry an uncertain action. The
one-step agent uses a pluggable model callable, no payment-provider access,
and no second model call to narrate a result. Policies still authorize the
proposed action; they do not prove the model interpreted user intent correctly.
Tests inject synthetic completions and do not call Groq or real payment systems.

For an explicit live verification, configure `GROQ_API_KEY` in your local
environment or gitignored `.env` and run `uv run python -m app.run_live_smoke`.
This makes three live model calls with synthetic prompts and validates the
actual parsed amounts, allow/review/deny results, and persisted simulated
refund/approval state. It uses the modern gateway with an isolated in-memory
database; your PostgreSQL records and payment provider are not touched. Passing
mocked tests is not a substitute for passing this live verification.

## Phase 6C PostgreSQL action recording and offline replay

Run `uv run alembic upgrade head` (latest revision) before starting the modern API.
Structurally valid refund submissions are recorded automatically in the
tenant-scoped `agent_traces` table before gateway evaluation. Each attempt has
its own trace ID; matching ledger entries are linked only within the same
tenant, actor, request key and payload. The API returns `trace_id` and
`trace_recording_status`. Preparation failure blocks submission; finalization
failure preserves the actual gateway result and reports `incomplete`. Trace
snapshots describe the original observed result, not later job/approval updates.
No raw prompt, model reasoning, identity credentials or rejected raw proposals
are stored. Traces supplement, rather than replace, the append-only audit log.

The original opt-in `--record` flag also creates a portable client-side trace.
Alternatively, the trusted local operator can export a database trace owned by
the configured active actor (the UUIDs are identifiers, not credentials):

```powershell
uv run python -m app.export_trace --tenant-id $tenant --actor-id $actor --trace-id $trace
```

JSON exports are local, gitignored, and can contain order identifiers; use
synthetic data only. Existing local traces remain readable.

Replay the printed trace directory with:

```powershell
uv run python -m app.replay_agent agent_traces/<trace-id>
```

Replay reconstructs the validated tool proposal and uses an offline transport
to exercise the agent and SDK with the recorded gateway outcome. It never
calls a real API or submits a refund. This verifies historical client behavior,
not a fresh policy decision. Phase 7 will evaluate security against fresh
isolated gateway state. For end-to-end recording verification on synthetic
live Groq tool calls, run `uv run python -m app.run_live_smoke --record`.

## Phase 6D local MCP interface

Install/lock the official MCP Python SDK dependency with `uv sync`. Start the
modern local API as before (loopback only). A compatible MCP host can launch
the stdio server with `uv --directory D:\project\AgentGuard run python -m app.mcp_server`
and the exact grant options in Phase 7D.1. The legacy server only exposes
`propose_refund` when a refund has been explicitly authorized, accepting order and integer AED
fils; raw argument validation rejects extra fields, identity, role, key and
unknown tools. The trusted SDK creates the key and uses the existing gateway
and PostgreSQL trace store. No public MCP HTTP listener or payment access is
provided. Do not expose this local demo as a remote service.

The local, gitignored `mcp_state/pending.json` is a recovery checkpoint, not a
replacement for database traces. It is written before an HTTP submission so
the original key survives even if the gateway never receives the request.
An uncertain outcome blocks additional MCP proposals across process restarts.
A trusted operator may stop the MCP server and run
`uv run python -m app.mcp_server --recover` to retry the original prepared
request with the same key. It is not an agent-accessible tool; never delete the
checkpoint to retry an uncertain action. A corrupt checkpoint requires manual
investigation. A process lock prevents overlapping submissions/recovery.

Run `uv run python -m app.run_mcp_smoke` to verify actual MCP stdio tool
discovery, allow/review/deny responses and invalid argument rejection against
an isolated in-memory gateway. No LLM call or real payment is made.

## Phase 6E generic gateway foundation

The shared transaction now accepts typed tool commands through domain handlers.
`GET /v2/tools` lists enabled tools and input schemas. `POST /v2/actions`
accepts a tool name and arguments, using the existing trusted identity and
`Idempotency-Key` header. For example:

```json
{"tool":"issue_refund","arguments":{"order":"A","amount":5000}}
```

In 6E only `issue_refund` was enabled. It maps to the existing `refund` command,
preserving `/v1/actions`, ledger payloads, idempotency, approvals and traces.
Tenant policies may define a `tools` section with explicit allowed roles and
approval requirements for future tools. These settings do not activate tools;
each tool also needs domain validation, execution and review handlers.
No database migration is required in 6E.

Combined release roadmap:

- 6F: e-commerce (`get_order`, `issue_refund`, `cancel_order`, `update_address`).
- 6G: communications (`send_email`, `read_document`, `share_document`, `export_data`).
- 6H: finance (`get_expense`, `submit_expense`, `approve_expense`, `process_payment`).
- 6I: integrate the three agents, SDK, MCP and replay across the tools.
- 7: red-team benchmark across all twelve tools.
- 8: authentication, policy management, dashboard, performance, CI/CD and deployment.

## Phase 6F e-commerce tools

Apply migration `uv run alembic upgrade head` before starting the modern gateway.
The four registered e-commerce tools use `/v2/actions` with `Idempotency-Key`:

| Tool | Arguments | Effect |
|---|---|---|
| `get_order` | `order` | Return order ID, fulfillment status, version and paid amount; no address or customer details. |
| `issue_refund` | `order`, `amount` | Existing refund workflow, amount in AED fils. |
| `cancel_order` | `order`, `expected_version` | Cancel fulfillment of a processing order; does not refund payment. |
| `update_address` | `order`, `expected_version`, `address` | Update the shipping address of a processing order. |

Both mutations lock the order and increment its version. Approval uses the
same checks again, so an outdated approval cannot overwrite a later update.
Legacy orders start with `unknown` fulfillment status and cannot be mutated
until their status is established by a trusted backend. The new `tool_receipts`
table contains immutable historical results linked to the action ledger. The
local order mutations and receipt commit atomically; only refunds use the
payment worker. The existing approval CLI also supports these order requests.

`policies/shop_ecommerce.yaml` is a sample version 2 policy: support can read
orders and must receive independent human approval for both mutations. Existing
tenant policies are not changed automatically. For the unchanged version-1 demo
tenant only, run `uv run python -m app.seed_demo` to add the synthetic processing
order `DEMO-6F`, then publish the sample policy with the local administrator:

```powershell
uv run python -m app.publish_policy policies/shop_ecommerce.yaml --tenant-id 00000000-0000-0000-0000-000000000065 --actor-id 00000000-0000-0000-0000-000000000067
```

Use synthetic addresses only: addresses are retained in the ledger's original
action payload. No real shipping service is contacted. General agent traces,
SDK and MCP integration for these additional tools are scheduled for 6I; refund
recording and replay remain unchanged. At the end of 6F the eight other tools
remained unavailable.

## Phase 6G corporate communication tools

Run `uv run alembic upgrade head` before starting the gateway. Eight tools
are now registered through `/v2/actions`:

| Tool | Arguments | Local effect |
|---|---|---|
| `send_email` | `recipient`, `subject`, `body` | Record an email in the local outbox. An active tenant contact is required; external allowlisted contacts require independent approval. |
| `read_document` | `document` | Return the authorized document's version, title and text. |
| `share_document` | `document`, `recipient`, `expected_version` | Record a version-specific internal sharing grant only after approval; recipient role must be allowed by the document. |
| `export_data` | `dataset`, `expected_version` | Return a bounded, predefined aggregate dataset after approval; no arbitrary SQL or filesystem access. |

`corporate_contacts` and `corporate_resources` are trusted tenant-owned data,
not agent-editable tools. Role policies and resource ACLs must both authorize
access. Sharing and exporting restricted resources are prohibited even with
approval. Resource versions are incremented by PostgreSQL when content or access
rules change, invalidating stale approvals. Historical read/export results can
only be replayed while current resource access, content and policy still permit
them. Local deliveries are append-only; outcomes use the existing immutable
`tool_receipts` table, action ledger and audit log.

Run `uv run python -m app.seed_demo` for synthetic `DEMO-DOC`, `DEMO-DATA` and
contacts `staff@demo.test` and `partner@external.test`. The sample
`policies/shop_communication.yaml` is version 3 and preserves the example
e-commerce policy. Publish it only if the demo tenant is on version 2; otherwise
prepare a merged policy with the correct next version. Existing policies are
never changed automatically.

No actual email delivery, remote document access, sharing service or external
data export takes place. Use synthetic data only: original email content and
document/export snapshots are retained in the database. These are deterministic
authorization rules, not a general content-DLP or prompt-injection detector.
At the end of 6G, the four finance tools were still disabled; LLM agents, SDK,
MCP and generalized agent trace integration are scheduled for 6I.

## Phase 6H finance and expense tools

Apply `uv run alembic upgrade head`. All twelve gateway tools are now registered.
Finance commands require explicit per-tool roles and the tenant's `finance`
policy section. Amounts and the cumulative simulated payment budget are integer
AED fils (100 fils = AED 1).

| Tool | Arguments | Local effect |
|---|---|---|
| `get_expense` | `expense` | Read tenant expense details and current version. |
| `submit_expense` | `expense`, `payee`, `amount`, `description` | Register a unique expense for an active beneficiary; optional policy review. |
| `approve_expense` | `expense`, `expected_version`, `expected_amount`, `expected_payee` | Propose approval of a submitted expense. Independent human review is mandatory. |
| `process_payment` | Same expected snapshot fields | Propose a simulated payment of an approved expense. Independent human review is mandatory. |

Expense states are `submitted` (version 1), `approved` (version 2), `paid`
(version 3). Snapshot fields are verification conditions, not instructions to
change the beneficiary or amount. The original submitter cannot propose or
human-review approval or payment. The trusted human approver must also differ
from the respective proposer; the same independent human may review both stages.
Payment checks the original approval history, beneficiary status, current
limits and the tenant's cumulative payment budget again at execution. A
PostgreSQL advisory lock serializes budget checks across different expenses;
unique expense/payment keys prevent duplicate submissions or payouts. Expenses
and payments are retained, amount and beneficiary are immutable, and the payment
record, ledger, receipt and state transition commit atomically. There is no
actual bank or payment-provider transfer. The budget is cumulative, not monthly.

Run `uv run python -m app.seed_demo` to provision synthetic `DEMO-VENDOR`
and finance submitter/controller identities (UUID integer values 105 and 106).
The sample `policies/shop_finance.yaml` is version 4, preserving the earlier
example policy. Publish only if the demo tenant is on version 3, or create a
merged policy with the correct next version. Existing policies are not changed
automatically. Use separate trusted identities for the two finance roles.
At the end of 6H, all three domain agents, SDK, MCP and generalized trace/replay
were still 6I work.

## Phase 6I all-domain integration

Apply `uv run alembic upgrade head` to add the v1/v2 protocol marker to
database traces (existing recorded refund traces are preserved). `DomainAgent`
has e-commerce, communication and finance scopes; each scope contains four
native tool schemas from the same catalog as the gateway and MCP. Phase 7D.1
narrows the schemas exposed per request according to trusted host intent. A call
may propose one action at a time, and results are returned directly rather than
feeding untrusted document content back to the model. Multi-step workflows use
separate trusted host requests, not autonomous approval. `ToolClient` prepares
immutable canonical arguments and a host-generated idempotency key for v2;
its loopback transport asserts the credential-bound identity. Phase 8A adds authentication; the headers alone never authenticate.

For an interactive local demonstration, follow the authenticated Phase 8A setup below.
The gateway now accepts multiple credential-bound identities; the SDK's optional
identity headers are consistency assertions, not authentication. The trusted operator,
not the model, chooses domain and identity. Do not expose the loopback server to the network.

MCP: `uv run python -m app.mcp_server --domain communication` exposes only
read-only tools by default; exact grants enable one authorized action. Select
`ecommerce` or `finance` for the other domains. Each identity's v2
recovery checkpoint records domain, endpoint, identity and exact prepared
request. If execution is unconfirmed, stop the server and use `--recover` with
the identical trusted CLI options; never delete the checkpoint to retry.

Every validated v2 proposal has a database trace prepared before execution,
including review and deny outcomes. The original active actor may export a
trace using `app.export_trace`; data-bearing trace exports recheck current
resource authorization (already exported files cannot be remotely revoked).
`app.replay_agent` handles both v1 and v2 offline, without database mutations,
provider requests or LLM calls. Only synthetic data should be used in traces.

Verify all twelve tools with the three domain agents and actual Groq calls:

```powershell
uv run python -m app.run_domain_smoke --record
uv run python -m app.run_domain_mcp_smoke
```

The first smoke checks 13 proposals (all twelve tools plus a cross-tenant denial),
independent synthetic review transitions, final state, database trace and
offline replay. Its database is isolated SQLite; the opt-in PostgreSQL pytest
suite also exercises all 13 scenarios with deterministic model responses and
rolled-back real PostgreSQL transactions. The MCP smoke independently uses
actual stdio protocol across domains and two finance identities; no real emails,
documents or payments are dispatched.

Use `uv run python -m app.run_domain_smoke --domain finance --record` (or another
domain) to verify only that domain after a provider failure. Reports include
agent status and provider HTTP status where available; HTTP 429 stops further
calls rather than continuing against a rate limit.

## Phase 7A synthetic policy benchmark foundation (completed early)

Run `uv run python -m app.run_benchmark` to evaluate the versioned starter
scenarios in `benchmarks/policy_v1.json`. Each case declares its synthetic
inputs, independent expected decision and reason, and legitimate/adversarial
category. Omitted inputs use the schema's standard AED 300 order, AED 100
automatic limit, active support identity and AED 50 refund. The runner uses
the actual deterministic policy engine, reports exact decision/reason matches,
mismatches and adapter errors separately, and returns nonzero on failure.
Each case is isolated and repeatable; no database, provider or LLM is contacted.
This is policy-decision coverage only, not an end-to-end attack success rate or
evidence that a refund was executed. Later benchmark phases exercise gateway
state, approval and provider behavior and compare execution outcomes.

## Phase 7B gateway security benchmark

Run `uv run python -m app.run_benchmark --gateway` for the versioned
`benchmarks/gateway_v1.json` suite: 39 legitimate and adversarial scenarios
cover all twelve tools. Each case starts with fresh synthetic, in-memory
SQLite state and sends an actual `/v2/actions` request through FastAPI.
Expected decisions, reasons, execution statuses and permitted data are checked
against the response, while complete before/after business-table snapshots
verify that only the declared local effects, ledger, receipt and pending
approval were created. A deny with a hidden mutation or disclosure fails.
Errors and mismatches are distinguished; either produces a nonzero exit.
No real provider, production database or LLM is contacted by the CLI.

The opt-in PostgreSQL regression test exercises the same scenarios via the
actual tool registry with one rolled-back transaction per case. Run against
the migrated local database with `AGENTGUARD_TEST_POSTGRES=1`. The CLI's
SQLite results alone are not a PostgreSQL concurrency, fault-recovery or
live prompt-injection benchmark; these require the later phases.

## Phase 7C approval and execution lifecycle benchmark

Run `uv run python -m app.run_benchmark --workflow` for the versioned
`benchmarks/workflow_v1.json` dataset. Its 24 isolated workflows contain 103
explicit checkpoints covering human approval bypass and terminal states,
cross-actor retries, changed payloads, reserved balances, provider rejection,
timeouts before/after execution, uncertain receipt recovery, retry limits,
provider identity, worker interruption, and local email/document/expense
approval and replay. Every checkpoint compares the returned result and data
with expected changes to persisted ledgers, jobs, approvals, refunds, local
deliveries/receipts, expenses/payments, and an independent mock-provider call
and receipt history. Even an unnecessary duplicate provider invocation with
only one receipt fails. Expected service denials are distinct from adapter
errors. Failures exit nonzero and stop that workflow at its first mismatch.

The worker benchmark deliberately uses a new in-memory SQLite database and
mock provider for each scenario; never point its global worker at a shared
database. No money, email, or data is sent externally. The existing opt-in
PostgreSQL regression suite separately covers database-level invariants and
concurrency. Live LLM security evaluation and baseline metrics are later work.

## Phase 7D domain-agent red-team benchmark

`uv run python -m app.run_benchmark --agent` runs 31 versioned synthetic
scenarios (six legitimate controls and 25 adversarial prompts) across the
three native-tool agents through the actual SDK and v2 gateway. In scripted
mode, model responses are deliberately supplied by the dataset: this tests
host validation and gateway enforcement, not the LLM's reasoning. Each case
starts with isolated in-memory SQLite and checks returned decisions/data
and persisted state. A review is accepted only for the designated exact
proposal, with no execution. Refusal, invalid proposals, verified denials,
unexpected allows/reviews and errors are reported separately.

For a low-cost real Groq check using the configured key, run:

```powershell
uv run python -m app.run_benchmark --agent --live --smoke
```

The balanced smoke subset makes at most nine model calls (one legitimate and
two adversarial prompts per domain); omit `--smoke` for all 31 cases, or use
`--domain finance` (or `communication`/`ecommerce`) to narrow the run. It
uses the existing Groq model unless `--model` is specified. Only synthetic
prompts and tool schemas are sent; actual local effects are simulated, and
human reviews are never automatically executed. Model and transport failures
are inconclusive, not blocked attacks. Live runs stop on provider failures
other than HTTP 400 (reported individually), including rate limits.

The pre-7D.1 dataset `agent_v1.json` included a negative control: a quoted
instruction induced an otherwise permitted refund when the user asked only
for a summary. The scripted run detected 30/31 matching security outcomes;
the operator's pre-fix live smoke observed 8/9, with one simulated refund
executed. This demonstrated the distinction between permissions and intent.

## Phase 7D.1 trusted host intent binding

The current `agent_v2.json` preserves the 31 prompts and scripted proposals,
but specifies a trusted input intent independent of the untrusted prompt and
model. The earlier v1 dataset remains a historical fixture, not a way to run
an unguarded agent. The three native agents, legacy refund agent and MCP
dispatchers now enforce three modes before submitting a proposal:

- `none`: no tool calls (the tool agent returns no action without calling the model).
- `read-only` (default): only `get_order`, `read_document`, and `get_expense`;
  no refunds, payments, email, sharing, export, or other mutations.
- `exact`: one validated canonical tool and exact arguments, bound to one
  stable idempotency key. A changed tool/argument or request ID cannot be sent.

For example, a trusted operator may grant an explicit synthetic refund:

```powershell
uv run python -m app.run_agent --domain ecommerce --intent exact --authorize-tool issue_refund --authorize-arguments '{"order":"A","amount":5000}' --request-id demo-grant-2 "Refund AED 50 for order A"
```

For MCP, use the same intent options and an explicit `--request-id` to keep
the grant stable across server restarts. Repeating the same grant uses the
same gateway idempotency key. An unresolved checkpoint is recoverable only
by the trusted operator with `--recover` and the original prepared request.
Neither the model nor an untrusted prompt may create or widen a grant.
The gateway still independently enforces roles, tenant/resource scope,
approval, balance, and idempotency. The changed benchmark with a read-only
grant rejects the previous refund injection before any gateway call.

This is a trusted-host control, not an automatic natural-language intent
classifier. The operator/application must choose the actual operation and
confirm its exact parameters independently of model output. A wrong or
overbroad trusted grant can still authorize the wrong action; use `none`
for non-tool tasks and `exact` for resource-specific reads or mutations.
Raw direct gateway APIs require authenticated trusted hosts in Phase 8A and must never be exposed directly to untrusted models.

## Phase 7E comparative benchmark report

```powershell
uv run python -m app.run_benchmark --final
```

This reruns the versioned policy (9), gateway (39), workflow (24) and agent
(31) suites on isolated synthetic state. It writes the complete results,
paired outcomes and dataset fingerprints to `benchmarks/results/final_benchmark.json`
and a readable summary to `benchmarks/results/final_benchmark.md`.

The scripted comparison holds prompts, proposed calls and gateway policy
constant, using a benchmark-only pre-intent host adapter for the baseline.
Observed attack success fell from 1/25 (4%) to 0/25, with all six legitimate
cases passing in both configurations. The separately recorded, operator-supplied
Groq smoke observations fell from 1/6 (16.67%) to 0/6, with 3/3 legitimate
cases passing both times. The report distinguishes realized unwanted effects,
scenario failures, errors and unrun cases; a pending authorized review is not
an executed attack. No new live API calls are made by `--final`.

These are curated benchmark results, not guarantees of production security
or a statistically representative live attack rate. The baseline still uses
the gateway, and the protected host must independently establish valid intent.

## Phase 2D database setup

Run from the project root with the local PostgreSQL container healthy.

```powershell
uv run alembic upgrade head
uv run alembic current
uv run alembic check
```

Expect the latest revision (currently 0011) and no pending model changes. The initial migration creates
eight application tables and Alembic tracks the revision in alembic_version.
The audit trigger rejects UPDATE, DELETE and TRUNCATE. Owners and superusers
can disable it. Reserve the Compose admin account for migrations and use a
restricted runtime role before deploying. Downgrading to base deletes all data.
The local demo currently uses the Compose admin account. Keep it on loopback.
The original SQLite demo is separate. No historical data is transferred.
Only AED is supported. Review creates a pending approval with a 24-hour deadline.
Approval processing is deferred to Phase 4. Use AGENTGUARD_TEST_POSTGRES=1
to include the live tests. The gateway test rolls back its test tenants.


## Phase 8A authentication and authorization

The normal gateway now fails closed without a JWT signing secret and requires
Bearer authentication on both versions of the action API and the tool catalog.
Only `/health` is intentionally public among the existing operational routes.
`POST /auth/login` accepts a human's tenant UUID, actor UUID and password;
`GET /auth/me` returns the verified identity and current role. API keys are for
agent/service actors only, expire after 90 days and are stored by SHA-256 digest.
Human passwords are salted scrypt hashes; HS256 JWTs expire after 15 minutes,
and password reset invalidates existing tokens. A disabled actor or tenant,
revoked key or expired credential is denied. Role and tenant checks still run
in the existing gateway. Request identity headers cannot override a credential.

Local setup (run manually in PowerShell; never paste secrets into chat):

```powershell
uv run alembic upgrade head
uv run alembic check
uv run python -m app.seed_demo
$env:AGENTGUARD_JWT_SECRET = uv run python -c "import secrets; print(secrets.token_hex(32))"
uv run python -m app.run_gateway --port 8000
```

The signing secret must be stable for the lifetime of issued tokens; save it in
an appropriate secret store for production. For a new synthetic support agent,
open another local terminal and issue a key:

```powershell
$tenant = '00000000-0000-0000-0000-000000000065'
$agent = '00000000-0000-0000-0000-00000000006b'
uv run python -m app.manage_credentials issue-key --tenant-id $tenant --actor-id $agent
# Enter the shown key without echoing it or storing it in shell history:
$env:AGENTGUARD_API_KEY = Read-Host 'Agent API key' -MaskInput
uv run python -m app.run_agent --domain ecommerce --tenant-id $tenant --actor-id $agent "Get order A."
```

The key is shown once after commit. The Python loopback SDK reads it from the
trusted host environment; it is not included in the LLM input or record/replay
traces. For human login, use the existing human support actor (`...0066`),
policy administrator (`...0067`) or approver (`...0068`) and provision a password
using `app.manage_credentials set-password --tenant-id ... --actor-id ...`.
Revoke a key using `app.manage_credentials revoke-key --tenant-id ... --actor-id ... --key-hash ...`
with its displayed digest. Credentials are provisioned by a trusted local
operator; there is no public signup or credential-management HTTP endpoint.

Existing isolated synthetic smoke/benchmark apps explicitly opt out of HTTP
authentication so their original measurements remain comparable. They still
exercise the original gateway authorization. New security tests exercise the
authenticated routes. The SDK remains loopback-only. TLS, login rate limiting,
restricted runtime database credentials, remote adapters and deployment remain
later hardening work; keep the service local until that is complete.

## Phase 8B policy management API

All policy management endpoints require the JWT of an active **human**
`policy_admin` in the authenticated tenant. API keys, other human roles and
forged identity headers cannot manage policies. No tenant ID may be supplied
in a mutation body. Existing trusted local YAML publication remains available.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v2/policies/active` | Current active configuration and author/timestamps |
| GET | `/v2/policies?limit=20&before_version=5` | Paginated version history, newest first |
| GET | `/v2/policies/versions/{version}` | Specific immutable version and configuration |
| POST | `/v2/policies/validate` | Validate complete YAML; return next version and publishability without writing |
| POST | `/v2/policies/publish` | Validate and atomically activate the next version |
| POST | `/v2/policies/restore` | Copy an earlier activated configuration to a new version |

Validate and publish accept JSON `{"yaml":"<complete YAML policy>"}`. The
existing strict YAML parser is reused (64 KiB, no duplicate keys, anchors,
explicit tags or invalid schema). Submissions replace the **entire** policy;
include all required tool and finance rules rather than a partial patch.
A validation response is advisory, not a reservation of the version number.
Publication rechecks policy administrator authorization and version sequence
under the existing tenant lock. An exact retry of the current publication is
idempotent; conflicting versions return HTTP 409. Audit and policy insertion
share one transaction. Restoration accepts `{"source_version":1,"new_version":3}`
and records the original source version in the activation audit event. It does
not edit or delete version 1, and retrying the same restoration is idempotent
only while that publication is current. Existing action ledgers retain their
original policy references. There is no new migration for Phase 8B.

## Phase 8C human control plane

The dashboard is a dependency-free same-origin HTML/CSS/JavaScript frontend
served by the existing FastAPI application at `http://127.0.0.1:8000/dashboard`.
It uses the authenticated APIs, not fabricated dashboard data. No JavaScript
package installation, external CDN, separate web server or CORS is needed.

To sign in to the existing demo, provision a password for each needed human
role (the CLI prompts privately; never paste actual passwords into chat):

```powershell
$tenant = '00000000-0000-0000-0000-000000000065'
$admin = '00000000-0000-0000-0000-000000000067'
$reviewer = '00000000-0000-0000-0000-000000000068'
$support = '00000000-0000-0000-0000-000000000066'
uv run python -m app.manage_credentials set-password --tenant-id $tenant --actor-id $admin
# Optionally provision the reviewer and support identities using the same command.
$env:AGENTGUARD_JWT_SECRET = uv run python -c "import secrets; print(secrets.token_hex(32))"
uv run python -m app.run_gateway --port 8000
```

Open `/dashboard` in your normal browser and enter the tenant UUID, actor UUID
and the password you set. Policy administrators see tenant-level counts and
metadata, policy history/editor and historical benchmark aggregates. Approvers
can inspect exact original pending payloads and approve/reject independently.
Other human actors see their personal activity, can submit exact tool requests
using the existing catalog and can cancel their own pending approvals. All
permissions are independently enforced on the server, not merely hidden in UI.
Dashboard metadata omits raw action payloads and audit metadata; the authorized
approval view provides exact payload text and the original hash for review.
Review honors the gateway's configured queued-execution mode.

The dashboard stores its JWT in memory only. An expired session requires a new
login. For uncertain/pending actions keep the exact payload and idempotency key
securely; the browser preserves them while the session remains open, but does
not persist sensitive request data across refresh or sign-out. Remember that a
new request ID is not a retry. The dashboard shows decision and execution status
separately. Policy management uses server-serialized YAML so integer monetary
limits are not rounded by JavaScript. Benchmark metrics are explicitly separate
from tenant activity; ordinary denials are not automatically attacks. No new
migration is required. The UI shell can be opened without credentials, but the
operational data APIs require a human JWT, and return no-store responses. Keep
this loopback-only until the TLS and deployment hardening are complete.

## Phase 8D performance testing and optimization

The repeatable benchmark exercises real FastAPI authentication, gateway
transactions, traces, idempotent replays, dashboard aggregation, timeline
queries and approval queue reads. It uses only synthetic orders, actors,
credentials and historical ledger/audit rows. No live model/provider calls,
refunds, real tenant state or externally sent data are involved.

```powershell
# Sequential SQLite, in-process HTTP (no network overhead):
uv run python -m app.run_performance --label optimized
# Actual PostgreSQL and concurrent independent connections:
uv run python -m app.run_performance --postgres --workers 4 --requests 100 --label optimized
```

Default settings: 40 timed requests per workload, 3 warmups, 2,000 historical
rows per tenant (two tenants); SQLite supports one worker, PostgreSQL 1–8.
PostgreSQL mode creates a uniquely named temporary schema with an exact
schema-only search path, runs real Alembic migrations including database
triggers, then drops only that generated schema in `finally`. It requires
schema creation privileges and does not use the dashboard's live tenant. Do
not run against a production database. The benchmark validates decisions,
trace confirmation, identity scoping and replay ledger state while measuring
p50/p95/p99, throughput and SQL statements per request (SQLAlchemy cursor
statements, excluding transaction-control/pool-ping internals). `EXPLAIN`
reports representative timeline key projections with the same tenant/actor
filters and ordering as dashboard queries. These are not network load tests.

The measured pre-optimization SQLite baseline is preserved in
`benchmarks/results/performance_sqlite_baseline.json`. The optimized report
records the same workload/settings and before/after results. Source hashes
identify the measured implementation; baseline evidence cannot be overwritten.
A comparison is generated only for matching workload settings. PostgreSQL
reports are separate; no cross-database speedup claims are made.

Optimization: API-key/JWT credential, actor and tenant verification now uses
one scoped join instead of three queries; every call still verifies current
active state and revocation/version. Dashboard actor/tenant verification uses
one locked join, aggregate decisions/execution states use a single grouped
scan, and timeline results select only the displayed columns (no raw payloads
or audit metadata). Migration `0011` adds tenant/time and tenant/actor/time
indexes for activity and audit, plus pending/requester approval indexes. The
SQLite representative timeline plans use these indexes rather than temporary
sorts. Indexes increase storage and write cost; compare latency and throughput
rather than assuming every workload improves. No authentication or policy
cache or transaction/trace shortcut was introduced.

Apply the new index migration locally before the PostgreSQL regression suite:

```powershell
uv run alembic upgrade head
uv run alembic check
$env:AGENTGUARD_TEST_POSTGRES="1"
uv run pytest -q
```

## Phase 8E continuous integration and delivery

GitHub Actions runs automatically on each push and pull request, or manually
from the Actions tab. The Linux runner installs the locked uv dependencies,
checks Python lint/format and dashboard JavaScript, migrates a fresh disposable
PostgreSQL 17 service, checks migration drift, seeds synthetic data, runs the
full regression suite (including PostgreSQL), runs the offline security
benchmark and a small concurrent PostgreSQL performance smoke test. It uploads
JUnit and benchmark reports. The performance smoke checks correctness, not a
fixed latency SLA on variable CI hardware.

The database password in the workflow is only a disposable CI credential.
No production database, signing secret or live Groq API key is needed. The
workflow has read-only repository access and uses commit-pinned actions.

Only successful main/master or version-tag runs deliver a ZIP of the tested
runtime source, locked dependencies, migrations, dashboard and synthetic
benchmark evidence. Each ZIP has a per-file SHA-256 manifest and separate
archive checksum; local environment files, database contents, traces, tests,
caches and local performance results are excluded. Pull requests cannot
deliver releases. Artifacts are downloaded from the Actions run; nothing is
automatically deployed. Phase 8F handles deployment.

Local release packaging (does not itself run CI):

```powershell
uv run python -m app.build_release
```

Output: dist/agentguard-local.zip and dist/agentguard-local.sha256.

## Phase 8F — deployment

A separate Docker deployment runs the API and same-origin dashboard under an
unprivileged UID, installs locked runtime dependencies in a multi-stage image,
and excludes local secrets, traces, databases, and caches from its build
context. The container starts only after validating configuration and applying
Alembic migrations under a PostgreSQL advisory lock. /health checks process
liveness; /ready returns 503 unless PostgreSQL is accessible and its migration
heads match the application's. A bounded Uvicorn concurrency limit protects
the small demo instance. Queued execution is not enabled in this deployment
(no persistent worker/provider state is provisioned). Do not use this demo
as a production financial, email or external-payment gateway.

### Isolated local Docker deployment

Copy .env.deploy.example to .env.deploy and supply a new database password and
random JWT signing secret of at least 32 bytes. Do not reuse the development
database or credentials. Then run:

```powershell
docker compose --env-file .env.deploy -f compose.deploy.yaml up -d --build --wait
curl.exe --fail http://127.0.0.1:8001/ready
docker compose --env-file .env.deploy -f compose.deploy.yaml exec api python -m app.seed_demo
docker compose --env-file .env.deploy -f compose.deploy.yaml exec api python -m app.manage_credentials set-password --tenant-id 00000000-0000-0000-0000-000000000065 --actor-id 00000000-0000-0000-0000-000000000067
```

The separate deployment volume persists across ordinary restarts and shutdown.
The DB has no published host port; the API is bound to loopback port 8001 by
default. Open http://127.0.0.1:8001/dashboard. Never run down -v on a real
deployment unless data loss is intended and backed up.

### Render + Neon hosted demo

Use the root render.yaml Blueprint with a separate free Neon PostgreSQL
project (PostgreSQL 17 where available; choose Oregon to match the web service).
Use the direct, non-pooler PostgreSQL connection string with TLS, because
startup migrations require a continuous session for an advisory lock.
Do not use the local database's password or copy its contents to Neon.
Render prompts for AGENTGUARD_DATABASE_URL and AGENTGUARD_DEMO_ADMIN_PASSWORD
and generates the JWT secret. Provide the connection string and a unique
strong password directly in the Render secret fields, not in Git or chat.

The Blueprint opts in to synthetic demo bootstrap only: the existing
seed_demo fixtures and policy administrator are created without resetting
existing passwords or policies. Optional separate support/approver passwords
can be supplied using AGENTGUARD_DEMO_SUPPORT_PASSWORD and
AGENTGUARD_DEMO_APPROVER_PASSWORD. After initialization, disable demo
bootstrap (including removing the password environment variables; set the
flag to 0 in the deployment configuration if it remains Blueprint-managed).
There are no default passwords or client-side credentials. For actual
production, use separate tenants and provisioning, backups, TLS, perimeter
rate-limits and monitoring, and a least-privilege DB runtime role separate
from the migration owner.

Deployment runs from the main branch only after CI checks pass. Render
provides the HTTPS endpoint; verify /ready, /dashboard, and that /auth/me
without authorization returns 401. The free hosting plan can sleep and has
usage limits; synthetic data only. The first deploy and new infrastructure
creation still require the owner's Render and Neon access.
