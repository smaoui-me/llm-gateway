# Daily token budgets

Budgets use PostgreSQL in every environment. Redis still controls traffic rate.
There is no in-memory or SQLite substitute, and no automatic provider fallback.
The ledger tracks tokens, not money or provider invoices.

```mermaid
flowchart TD
    Request[Chat request] --> Validate[Authenticate and validate]
    Validate --> Rate[Redis admission if enabled]
    Rate --> Budget{Team has a budget?}
    Budget -- No --> Provider[Call configured provider]
    Budget -- Yes --> Reserve[PostgreSQL: reserve estimate atomically]
    Reserve -- Insufficient --> Deny[429 team_budget_exhausted]
    Reserve -- Database unavailable --> Stop[503; no provider call]
    Reserve -- Accepted --> Dispatch[Record dispatched before sending]
    Dispatch --> Provider
    Provider -- Complete with valid usage --> Settle[Settle actual usage exactly once]
    Provider -- Interrupted or usage unknown --> Hold[Keep reservation held]
    Hold --> Review[Operator reconciliation with evidence]
```

## Accounting rules

```mermaid
stateDiagram-v2
    [*] --> reserved: durable reservation
    reserved --> dispatched: persist before provider call
    dispatched --> settled: complete response and valid usage
    reserved --> uncertain: request ends without known usage
    dispatched --> uncertain: failure or disconnect
    uncertain --> settled: confirmed usage with evidence
    settled --> settled: identical settlement has no extra effect
```

| Rule | Behavior |
| --- | --- |
| Budget period | UTC calendar day at reservation time, determined by PostgreSQL. Settlement always charges that original day. |
| Available capacity | Daily limit minus consumed tokens minus outstanding reservations. |
| Reservation estimate | Same byte-based prompt allowance plus output cap used for rate admission. This is not a guaranteed provider tokenizer bound. |
| Known final usage | Valid integer prompt + completion counts must equal total. Settle once and release the unused reservation. |
| Actual exceeds estimate | Record the entire actual amount; expose the excess as `over_budget_tokens` and block further admission when exhausted. A hard billed-cost cap is not guaranteed. |
| Missing or partial usage | Hold the entire estimate. Do not treat partial counts, a timeout, a 429, a disconnect, or a crash as proof of zero usage. |
| Process crash | Durable reservations remain held. No time-based automatic refund. |
| Next day | New admissions use a new account; old unresolved reservations remain attached to their original day. This is daily accounting, not a lifetime spending cap. |
| Policy change during the day | A different configured daily limit returns `budget_policy_conflict`; no counter reset. Use the existing limit until the next UTC period. Controlled policy migration is future work. |
| Rate bucket vs budget | Independent controls. Rate admission happens first and is not refunded when budget admission fails. Budget settlement does not refund Redis tokens. |
| Repeated HTTP request | Creates a new reservation. Settlement idempotency is internal accounting protection, not HTTP request deduplication. |

## Durable transactions

```mermaid
sequenceDiagram
    participant A as Worker A
    participant DB as PostgreSQL
    participant B as Worker B
    A->>DB: Begin; lock team/day account
    B->>DB: Begin; wait for same account lock
    A->>DB: Check capacity; create reservation; commit
    DB-->>B: Lock acquired; read updated capacity
    B->>DB: Admit or reject using updated totals
```

Transactions lock the account before the reservation in a consistent order.
They finish before provider I/O begins. PostgreSQL I/O runs in a bounded thread
pool so it does not block the ASGI event loop; this uses the same driver path on
Windows and Linux. Defaults are eight database connections per worker, a
five-second admission/pool wait, a two-second SQL lock timeout and a five-second
statement timeout. In-flight transactions finish or roll back when a request is
cancelled; the gateway does not abandon their worker threads.

Schema changes are explicit, checksummed migrations. The API never creates missing
tables or switches databases automatically. Migration execution is transactional
and serialized with a PostgreSQL advisory lock.

## Local setup (PowerShell)

Run from the repository root. Existing provider and team keys stay in ignored `.env`.

```powershell
.\.venv\Scripts\python.exe -m pip install -e '.[dev]'
docker compose up -d postgres redis
```

Add this development-only connection string to `.env`:

```dotenv
GATEWAY_DATABASE_URL=postgresql://gateway:gateway-local@127.0.0.1:5432/gateway
```

Apply the schema, then enable a small budget for the existing demo team:

```powershell
.\.venv\Scripts\python.exe -m llm_gateway.budgets migrate
.\.venv\Scripts\python.exe scripts/configure_budget.py --team demo --daily-tokens 2000
.\.venv\Scripts\python.exe -m uvicorn llm_gateway.main:app --reload
```

Stop an existing gateway before launching another on port 8000. The helper edits
only the selected team's budget policy and never displays or rotates credentials.
If the team already has an account today, keep its existing limit: changing the
number deliberately causes a conflict. An example policy fragment is
`"budget": {"daily_tokens": 2000}` inside that team's `GATEWAY_TEAMS` entry.
Omitting `budget` explicitly means that team has no daily budget.

For the complete Docker stack, `docker compose up --build -d` runs the migration
service before starting the gateway. Inside Compose, the database host is
`postgres`; for a host-run gateway it is `127.0.0.1`.

## Inspect a balance without spending provider tokens

In a second terminal at the repository root:

```powershell
.\.venv\Scripts\python.exe scripts/check_budget.py
```

Expected for a fresh 2,000-token account: `available_tokens: 2000`,
`reserved_tokens: 0`, `consumed_tokens: 0`. You can also open
`http://localhost:8000/docs`, authorize using `GATEWAY_DEMO_API_KEY`, and call
`GET /v1/budget`. Authentication restricts results to the caller's team.

## Test real JSON and streaming requests

These commands each make one real provider call using your existing keys:

```powershell
.\.venv\Scripts\python.exe scripts/check_budget.py --send --provider groq
.\.venv\Scripts\python.exe scripts/check_budget.py --send --stream --provider openrouter
```

The tool prints the balance before and after, the response, a reservation ID,
and the saved reservation. With a completed response and usage, expect:

```mermaid
flowchart LR
    Before[Available: 2000] --> Reserve[Example estimate: 600]
    Reserve --> Actual[Provider reports 300 tokens]
    Actual --> After[Consumed: 300<br/>Reserved: 0<br/>Available: 1700]
```

Numbers depend on the provider response. If usage is missing, the response may
complete while the reservation remains `uncertain` and its estimate stays held.
If the provider rejects the call, its original error is returned and capacity
also remains held pending evidence. Free-model availability is not assumed.

For a successful stream, settlement is attempted before forwarding `[DONE]`.
An accounting failure after headers appears as a `budget_settlement_pending`
SSE error followed by `[DONE]`; HTTP status is already 200. For JSON it is a 503.
Inspect the reservation before resending: a provider attempt may already have
completed. A lost database commit acknowledgement can also produce a 503 even
when the row was committed. The response includes its reservation ID where known.
If settlement fails after final usage was received, the gateway logs the
reservation ID and confirmed total token count for reconciliation, without
logging prompt text, response text or credentials.

## Prove budget rejection before a provider call

With the 2,000-token demo budget and the default 10,000-token Redis burst:

```powershell
.\.venv\Scripts\python.exe scripts/check_budget.py --send --max-completion-tokens 2048
```

The estimate exceeds the daily budget. Expect `429` and `team_budget_exhausted`,
with no new reservation or provider call. Daily consumed/reserved totals stay the
same; the separate Redis admission charge is retained. If an earlier Redis limit
rejects first, wait for its `Retry-After` before repeating.

## Test cancellation and an outage

Start a longer stream and press Ctrl+C while it is still generating:

```powershell
.\.venv\Scripts\python.exe scripts/check_budget.py --send --stream --prompt 'Explain database transactions with several examples.'
.\.venv\Scripts\python.exe scripts/check_budget.py --reservation '<printed-reservation-id>'
```

A mid-stream disconnect should leave an `uncertain` reservation. A stream that
finished before cancellation may already be settled. Neither result fabricates
zero usage. The deterministic disconnect tests below remove this timing race.

For an intentional outage of your local development database:

```powershell
docker compose stop postgres
.\.venv\Scripts\python.exe scripts/check_budget.py
docker compose start postgres
.\.venv\Scripts\python.exe scripts/check_budget.py
```

The budget endpoint returns 503 during the outage and its saved balance returns
after recovery. Budgeted chat is also blocked before dispatch; `/healthz` remains
a process-liveness endpoint, not a database readiness check. Keep the PostgreSQL
volume: `docker compose down -v` would delete the ledger.

## Reconcile unresolved reservations

These are privileged operator commands using database credentials, not public
HTTP endpoints. First inspect unresolved work:

```powershell
.\.venv\Scripts\python.exe -m llm_gateway.budgets pending --team demo
```

This lists the oldest 100 unresolved reservations. An `uncertain` request has
ended; obtain authoritative usage evidence before settling it. If a crashed
worker left `reserved` or `dispatched` rows, stop and verify that its process can
no longer send/finish the request. The current ledger does not store worker
identity; stop all gateway workers if ownership is unclear. Then explicitly mark
that row for reconciliation:

```powershell
.\.venv\Scripts\python.exe -m llm_gateway.budgets recover --id '<id>' --actor 'your-name' --evidence 'Incident reference and confirmation of worker termination' --confirm-worker-stopped
.\.venv\Scripts\python.exe -m llm_gateway.budgets settle --id '<id>' --actual-tokens 300 --actor 'your-name' --evidence 'Provider usage record reference confirming 300 tokens'
```

Use the actual verified count, not the illustrative 300. Zero requires evidence
of zero consumption. If usage cannot be established, leave it unresolved. Recovery
alone never refunds tokens; operator actions are audited. Repeating the same
settlement does nothing extra; a different amount is rejected.

## Automated tests and evaluation

Use a dedicated test database so integration fixtures never share application
accounts. Create it once (if it already exists, keep it):

```powershell
docker compose exec -T postgres psql -U gateway -d gateway -c "CREATE DATABASE gateway_test;"
$env:TEST_DATABASE_URL = 'postgresql://gateway:gateway-local@127.0.0.1:5432/gateway_test'
$env:TEST_REDIS_URL = 'redis://127.0.0.1:6379/0'
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts/evaluate_budgets.py --requests 1000 --concurrency 100
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
```

Tests apply schema migrations to the explicitly selected test database. They and
the evaluation create unique team names and delete only their own rows. No provider
keys or credits are used: HTTP provider mocks exist only in test/evaluation code.
Configured but unreachable dependencies fail tests; missing test URLs skip those
integration suites. CI supplies both URLs and uploads evaluation reports.

The evaluation uses two ASGI applications in one process with independent
database pools. It checks exact usage, released reservations, and unknown usage
under concurrency, with a 15-second database queue timeout. It exits nonzero on a
failed correctness check and writes `artifacts/budgets.json`. Redis is disabled
explicitly in this evaluation to isolate budget behavior. This is not a network
throughput benchmark. See [recorded results](evaluations/budgets.md).

## Deployment boundary

The Compose password and database-owner role are for local development. Use
managed secrets, TLS where required, a separate migration role, and a runtime
role with only the needed table/sequence permissions for deployment. Keep
PostgreSQL durability settings enabled and test backup/restore procedures.
Database persistence is not a substitute for backups or high availability.
Monetary pricing, automated provider reconciliation, HTTP idempotency, policy
migration and distributed tracing remain separate milestones. Automatic retries
and fallback are excluded by design; see [failure handling](resilience.md).

Implementation references: [PostgreSQL row locking](https://www.postgresql.org/docs/17/explicit-locking.html)
and [Psycopg transaction management](https://www.psycopg.org/psycopg3/docs/basic/transactions.html).
