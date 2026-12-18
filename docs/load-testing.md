# Load and failure evaluation

The runner uses asyncio and HTTPX, matching the gateway's concurrency model without adding a second gevent/Locust runtime. It sends real HTTP traffic to a separate gateway process and a separate synthetic provider. It uses real Redis and PostgreSQL. It never calls live model providers.

This is a finite **closed-loop** evaluation: each worker waits for its response before sending another request. It is not a fixed arrival-rate saturation benchmark. RPS means completed requests divided by elapsed stage time, including failures and client setup. Percentiles use nearest-rank observations; a tiny smoke run cannot characterize production tail latency.

## Run locally

1. Install dependencies from the repository root:

   ```powershell
   .\.venv\Scripts\python.exe -m pip install -e '.[dev,tracing,load]'
   ```

2. Start **dedicated disposable** dependencies (choose unused host ports):

   ```powershell
   docker run --rm -d --name gateway-load-pg -p 127.0.0.1:55440:5432 -e POSTGRES_USER=gateway_test -e POSTGRES_PASSWORD=local-test-only -e POSTGRES_DB=gateway_test postgres:17-alpine
   docker run --rm -d --name gateway-load-redis -p 127.0.0.1:6390:6379 redis:7-alpine
   docker exec gateway-load-pg pg_isready -U gateway_test -d gateway_test
   docker exec gateway-load-redis redis-cli ping
   ```

   Wait for both readiness checks to succeed. Do not point this evaluation at production dependencies.

3. Configure test provisioning connections, then run a smoke evaluation:

   ```powershell
   $env:TEST_DATABASE_URL = 'postgresql://gateway_test:local-test-only@127.0.0.1:55440/gateway_test'
   $env:TEST_REDIS_URL = 'redis://127.0.0.1:6390/0'
   .\.venv\Scripts\python.exe -m scripts.load_gateway --scenario all --requests 12 --concurrency 4 --output artifacts/load-smoke.json
   ```

   The PostgreSQL role needs CREATEDB. The runner creates/migrates a randomly named child database and drops only that database on completion. Every scenario gets a separate team and rate-limit namespace. Child servers ignore inherited gateway/provider settings and dotenv files. Real keys are unnecessary.

4. Run longer evaluations individually; inspect errors and ledger checks before increasing traffic:

   ```powershell
   .\.venv\Scripts\python.exe -m scripts.load_gateway --scenario normal --requests 1000 --concurrency 20 --output artifacts/load-normal.json
   .\.venv\Scripts\python.exe -m scripts.load_gateway --scenario ramp --requests 300 --concurrency 20 --output artifacts/load-ramp.json
   .\.venv\Scripts\python.exe -m scripts.load_gateway --scenario latency --latency 0.5 --requests 100 --concurrency 10
   .\.venv\Scripts\python.exe -m scripts.load_gateway --scenario failures --fail-every 3
   .\.venv\Scripts\python.exe -m scripts.load_gateway --scenario streaming --interrupt-every 4
   .\.venv\Scripts\python.exe -m scripts.load_gateway --scenario postgres-contention --lock-seconds 4
   ```

5. Inspect `artifacts/load-smoke.json`, then stop only the test containers you created:

   ```powershell
   docker stop gateway-load-pg gateway-load-redis
   Remove-Item Env:TEST_DATABASE_URL, Env:TEST_REDIS_URL
   ```

## Scenarios and interpretation

| Scenario | Injection / expectation |
|---|---|
| normal | Concurrent successful JSON requests; confirmed usage settles. |
| ramp | Three sequential concurrency stages: 1, configured concurrency, twice that concurrency. |
| budget | 100-token account; requests may receive 429 while concurrent estimates occupy capacity. |
| latency | Configurable mock delay; compare completion latency and resource use. |
| failures | Every Nth provider call returns 503; gateway returns 502, retains uncertain usage. |
| streaming | Every Nth stream ends early; HTTP remains 200, SSE error counts as failure; reservation stays held. |
| redis-outage | Explicit unreachable loopback Redis endpoint; 503 before reservation/provider attempt. Never stops shared Redis. |
| postgres-contention | A real transaction locks the team's account before traffic. Requests wait or get explicit backend errors; inspect tail latency and ledger. |

Reports include completed RPS, p50/p95/p99 total request latency, SSE first-content p95, error codes/rate, HTTP status distribution, gateway/mock CPU seconds and sampled peak RSS, provider attempt/completion counts, and durable budget state. Expected denials remain included in error rate and are identified by code.

Ledger checks compare account totals to reservations, actual usage to mock completions, attempts to reservation counts, and held+consumed to the configured budget. These are meaningful for the synthetic provider's fixed five-token usage, not a proof of arbitrary upstream billing. A failed ledger check or unexpected scenario error code exits nonzero. The Redis-outage scenario also requires every request to fail. See the [recorded smoke results](evaluations/provider-tracing-load.md).

Resource sampling covers the gateway and mock process only, at 50 ms intervals; transient peaks may be missed. PostgreSQL/Redis container resource use, host/network saturation, multi-host behavior, TLS/proxy overhead, and live model performance are not measured. Collect `docker stats` and deployment metrics separately when evaluating those limits. Processes are stopped after requests and durable cleanup complete; use the network streaming tests for graceful shutdown behavior.

## Regression commands

With the same isolated dependency environment variables:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/integration/test_provider_failures.py tests/integration/test_network_streaming.py tests/integration/test_tracing.py tests/integration/test_load_framework.py -q
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
```

Tests create their own child database too. Without test dependency URLs, database/Redis tests skip; that is not a successful full integration run.
