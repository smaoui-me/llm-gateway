# Explicit failures, one provider attempt

The gateway never retries a provider request and never switches providers after
an error. A caller selects Groq or OpenRouter, or uses the configured default.
The selected provider and configured model must pass the existing team policy.
`GATEWAY_TEAMS` and environment settings are the runtime policy source; the YAML
file in `config/` is documentation, not a second configuration loader.

```mermaid
flowchart TD
    Request[Request + generated request ID] --> Validate[Authenticate and validate provider/model]
    Validate --> Circuit{Optional Redis circuit allows request?}
    Circuit -- No --> Error[Explicit 503; zero provider calls]
    Circuit -- Yes or disabled --> Rate[Redis rate admission]
    Rate --> Budget[PostgreSQL reservation if configured]
    Budget --> Attempt[Exactly one selected provider attempt]
    Attempt -- Complete --> Settle[Settle confirmed usage]
    Attempt -- Timeout or failure --> Hold[Return error; hold unknown usage]
    Settle --> Result[Response and request ID]
    Hold --> Result
```

OpenRouter's `openrouter/free` is itself an upstream model router. The gateway's
single-attempt guarantee means one HTTP request to the selected service; it does
not control routing inside that service. Choose a specific upstream model if you
need a stable model identity, and verify that service's own routing policy.

## Deadlines

| Setting | Default | Meaning |
| --- | --- | --- |
| `GATEWAY_PROVIDER_TIMEOUT_SECONDS` | 60 | HTTP connect/read/write/pool operation timeout |
| `GATEWAY_REQUEST_DEADLINE_SECONDS` | 90 | Generation deadline measured from HTTP request entry; admission time consumes this allowance |
| `GATEWAY_CIRCUIT_ENABLED` | false | Explicitly enable shared Redis circuit admission |
| `GATEWAY_CIRCUIT_FAILURE_THRESHOLD` | 5 | Consecutive availability failures, in completion order, to open a circuit |
| `GATEWAY_CIRCUIT_COOLDOWN_SECONDS` | 30 | Wait before permitting a recovery probe |
| `GATEWAY_CIRCUIT_NAMESPACE` | llm-gateway:circuits:v1 | Isolated circuit state namespace shared by workers |

An occasional chunk or heartbeat cannot extend generation indefinitely. Once
the deadline expires, cancel the provider work and close its connection.

```mermaid
flowchart LR
    Deadline[Generation deadline expires] --> Headers{HTTP headers sent?}
    Headers -- No --> JSON[504 request_deadline_exceeded]
    Headers -- Yes --> SSE[SSE error then DONE; HTTP already 200]
    JSON --> Cleanup[Close upstream and preserve accounting]
    SSE --> Cleanup
```

This is not a hard limit on the entire socket lifetime. Admission has its own
Redis/database timeouts; in-flight database transactions must finish or roll back.
Cleanup and error delivery may extend beyond the generation deadline (upstream
close: 5 seconds, budget cleanup: 10 seconds, circuit feedback/error delivery:
2 seconds each, subject to the database worker's non-abandonment rules). JSON
accounting and response delivery also occur after generation completes.
Deployment proxies should separately bound slow request uploads and socket writes.

Unknown usage stays held. A timeout is not proof of zero consumption. Inspect the
`X-Budget-Reservation-ID` before manually resending a request.

## Circuit breaker

```mermaid
stateDiagram-v2
    [*] --> Closed
    Closed --> Open: configured consecutive availability failures
    Closed --> Closed: success resets failure count
    Open --> Open: reject with 503 and Retry-After
    Open --> Probe: cooldown expires; admit one caller
    Probe --> Closed: completed valid provider response
    Probe --> Open: dispatched failure or inconclusive result
    Probe --> Open: no dispatch; immediately eligible for another probe
    Probe --> Probe: abandoned probe lease expires; one replacement admitted
```

Redis atomically coordinates workers using a key per provider/endpoint/model.
Only one recovery probe is admitted across workers. Its lease is the configured
generation deadline plus 30 seconds. Generation and epoch fencing prevent late
results from older requests/probes changing a newer circuit, including after
key expiry or Redis state loss. Existing in-flight requests are
not cancelled when another request opens the circuit. Redis state is operational
health state, not the durable token ledger; a Redis reset starts circuits fresh.

Provider connection failures, timeouts, upstream server errors, invalid responses
and interrupted streams count as availability failures. Client cancellation,
client delivery stalls, rate limits, invalid requests, authentication errors and
local accounting failures do not increment the closed-circuit failure count.
A dispatched probe with a neutral outcome returns to cooldown rather than
claiming recovery. A permit that dispatched zero provider attempts releases its
probe immediately: the circuit remains recovery-eligible, not healthy. Redis
still permits only one replacement. Local rate/budget rejection therefore cannot
force every other team to wait through a new provider cooldown.

Circuit admission runs before rate/budget admission. An open circuit or unavailable
circuit store returns 503 without reserving budget or contacting a provider. No
in-memory substitute exists. With circuits explicitly disabled, Redis is needed
only if rate limiting is enabled.

Circuit outcome writes happen during request cleanup. If Redis fails after the
provider response was sent, the response cannot be replaced retroactively: log
`circuit_feedback_failed`/`circuit_feedback_timeout` and increment
`gateway_circuit_feedback_errors_total`. Never repeat the provider call or refund
unknown usage. An abandoned probe remains protected by its lease.

Workers sharing a circuit key must use the same circuit policy. A mismatch yields
`circuit_policy_conflict`; coordinate settings changes across workers. Changing
namespace starts fresh health state and should be an explicit operational action.

The state protocol is version 2. Version 1 keys are deliberately rejected rather
than rewritten silently. To upgrade, drain/stop old gateway workers, configure all
new workers with the same fresh `GATEWAY_CIRCUIT_NAMESPACE` (for example
`llm-gateway:circuits:v2`), and start/verify them together. This explicitly resets
provider health history; it does not change budgets or rate-limit namespaces.
Do not run old and new workers on separate namespaces while claiming shared
circuit protection. Remove old namespace keys only after old workers are stopped.

Circuit keys intentionally have no automatic TTL. Cooldown and probe lease
expiration are timestamps evaluated against Redis time, not key deletion. If a
key is externally expired, removed or lost, the next acquisition starts fresh
with a new generation. Feedback never recreates missing state and cannot change
the new generation. This prevents stale writes; it does not restore lost history.

See [the circuit test matrix](evaluations/circuits.md) for coverage and results.

## Request IDs, metrics and readiness

Every handled HTTP response receives a generated `X-Request-ID`. Client-supplied
IDs are not trusted or reused. JSON `ProviderError` responses also include it in
the error body; SSE clients can use the response header. `gateway_request` JSON
logs correlate provider, attempt count, outcome, error code, latency and confirmed
usage. No prompts, responses or credentials are included in these application logs.

| Endpoint / metric | What to check |
| --- | --- |
| `/healthz` | Process is alive; no dependency probes |
| `/readyz` | Teams/provider keys configured; enabled Redis responds; configured budget tables readable |
| `/metrics/` | Prometheus exposition |
| `gateway_requests_total` | Request counts by route template, provider, HTTP status and outcome |
| `gateway_provider_attempts_total` | Dispatched attempts by selected provider and provider outcome |
| `gateway_request_duration_seconds` | Full application lifetime, including cleanup |
| `gateway_stream_first_content_seconds` | Time until first text content is ready to send, excluding heartbeats |
| `gateway_confirmed_tokens_total` | Confirmed usage on completed responses; not durable billing totals |
| `gateway_circuit_feedback_errors_total` | Failed health-state writes after admission |

Readiness never calls a paid or free LLM and does not certify external provider
availability or database write privileges. Health/readiness/metrics are local
unauthenticated endpoints; restrict their exposure in deployment. Request IDs,
team names, raw paths and model IDs are not metric labels. A streaming HTTP 200
with a subsequent error is counted as an error outcome.

Metrics use one registry per application process. Use one Uvicorn worker per
container and scrape each replica individually; Prometheus multiprocess mode and
OpenTelemetry distributed traces are not implemented in this milestone.

## Manual walkthrough (PowerShell)

1. Open the repository root and start the real dependencies:

   ```powershell
   docker compose up -d postgres redis
   .\.venv\Scripts\python.exe -m llm_gateway.budgets migrate
   ```

2. Add these settings to your existing `.env` without replacing its team or
   provider keys:

   ```dotenv
   GATEWAY_CIRCUIT_ENABLED=true
   GATEWAY_CIRCUIT_FAILURE_THRESHOLD=5
   GATEWAY_CIRCUIT_COOLDOWN_SECONDS=30
   GATEWAY_REQUEST_DEADLINE_SECONDS=90
   ```

3. Stop the previous gateway, then start it in Terminal 1:

   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn llm_gateway.main:app --reload
   ```

4. In Terminal 2, check readiness and make a real provider call:

   ```powershell
   Invoke-RestMethod http://127.0.0.1:8000/readyz
   .\.venv\Scripts\python.exe scripts/check_budget.py --send --provider groq
   .\.venv\Scripts\python.exe scripts/check_budget.py --send --stream --provider openrouter
   ```

   Expect readiness 200, one request ID per chat, and either a real provider
   response or an explicit error. Each `--send` consumes provider quota. Inspect
   a failed call's reservation before repeating it. The budget helper requires
   the existing demo budget configuration described in [budgets.md](budgets.md).

5. Confirm observation without spending tokens:

   ```powershell
   (Invoke-WebRequest http://127.0.0.1:8000/metrics/).Content |
       Select-String 'gateway_' -AllMatches
   ```

   Find the printed request ID in Terminal 1's `gateway_request` log. Prompt text
   should not appear in that log. Metrics update after request cleanup.

6. Edge case: stop Redis in this local development stack:

   ```powershell
   docker compose stop redis
   ```

   Open `http://localhost:8000/docs`, authorize with `GATEWAY_DEMO_API_KEY`, then
   send `POST /v1/chat/completions` with:

   ```json
   {"provider":"groq","messages":[{"role":"user","content":"Hello"}],"max_completion_tokens":64}
   ```

   Expect **503 `circuit_store_unavailable`**, no provider attempt, and no budget
   reservation. `/readyz` returns 503, while `/healthz` still returns 200. Restore:

   ```powershell
   docker compose start redis
   ```

   Wait for readiness to return 200 before sending more chat requests. If circuits
   were disabled but rate limits enabled, the corresponding error is instead
   `rate_limiter_unavailable`.

7. Exercise controlled provider failures without touching live provider keys:

   ```powershell
   $env:TEST_REDIS_URL = 'redis://127.0.0.1:6379/0'
   $env:TEST_DATABASE_URL = 'postgresql://gateway:gateway-local@127.0.0.1:5432/gateway_test'
   .\.venv\Scripts\python.exe -m pytest tests/integration/test_resilience.py tests/integration/test_circuit.py -v
   .\.venv\Scripts\python.exe -m pytest tests/integration/test_budget_api.py -v
   ```

   Use the dedicated test database from [budgets.md](budgets.md). These tests use
   mock provider HTTP responses only in tests, real Redis/PostgreSQL, isolated
   keys/teams and cleanup of their own records. They exercise 100 concurrent
   recovery admissions across two Redis clients and require exactly one probe.
   They also prove that every provider error contacts only the selected service
   once, including streaming, and that deadlines retain unknown budget usage.

Implementation references: [AnyIO cancellation](https://anyio.readthedocs.io/en/stable/cancellation.html)
and [Redis atomic scripts](https://redis.io/docs/latest/develop/interact/programmability/eval-intro/).
