# Rate-limit evaluation

Measured on 20 November 2026 UTC (19 November locally). The raw
[JSON results](2026-11-20-rate-limits.json) are preserved with this report.

```mermaid
flowchart LR
    Load[5000 requests per scenario<br/>200 concurrent requests] --> A[Gateway app A]
    Load --> B[Gateway app B]
    A --> Redis[Real Redis 7 in Docker]
    B --> Redis
    Redis -- Admit --> Mock[Mock LLM response]
    Redis -- Deny --> Reject[429 with Retry-After]
```

Both gateway applications run in one Python process, with independent Redis
clients and shared team state. The host was Windows, Python 3.14.0, with 16
logical CPUs. Each app used a 32-connection pool and a 10-second Redis/queue
timeout for this load run; the normal application timeout defaults to 1 second.
No real provider calls or API credits were used.

## Measured results

| Scenario | Requests | Allowed | Rejected (429) | Unexpected errors | Provider calls | p50 | p99 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Request bucket exhausted | 5,000 | 25 | 4,975 | 0 | 25 | 772.520 ms | 966.426 ms |
| Token bucket exhausted | 5,000 | 25 | 4,975 | 0 | 25 | 754.482 ms | 1,045.521 ms |

Each scenario started with capacity for 25 calls. Its limiting bucket refilled
at 1 unit/minute, so no further complete request became affordable during the
run. The script also calculates an upper bound that includes elapsed-time refill.
Both scenarios passed every assertion:

```mermaid
flowchart TD
    Result[Recorded responses and Redis state] --> Limit[Admissions stay within capacity plus refill]
    Result --> Status[Only 200 and 429 responses]
    Result --> Calls[Provider calls equal admitted requests]
    Result --> Retry[Every 429 has a positive Retry-After]
    Result --> State[Neither bucket becomes negative]
```

Latency includes local admission queueing, authentication, Redis, and the mock
response. It excludes waiting for the evaluation's concurrency semaphore.
The runs lasted 22.189 and 22.959 seconds. These measurements establish admission
correctness under this load; they do **not** establish a low-latency target or
5,000 simultaneous clients. Network load testing with multiple OS processes and
the production deployment topology remains future work.

## Failure found and corrected

An earlier run returned occasional 503 responses while waiting for Redis
connections. No excess admissions occurred, but the run failed the
expected-status check. New arrivals could overtake waiting requests at the
connection pool. A fair semaphore queue now sits before the bounded pool.
Repeating the same 10,000-request evaluation produced the results above.
Cancellation tests verify that waiting and active requests release queue slots.

## Reproduce

```powershell
docker compose up -d redis
$env:TEST_REDIS_URL = 'redis://127.0.0.1:6379/0'
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts/evaluate_rate_limits.py --requests 5000 --concurrency 200
```

Local validation: **119 tests passed**, including all real Redis integration
tests. Ruff lint and format checks passed. The installable wheel contains the
Lua script; Docker Compose configuration preserves the team policy JSON.
CI repeats the tests on Python 3.11, 3.12, and 3.14, then runs a smaller
1,000-request-per-scenario evaluation on Python 3.12 and uploads its JSON report.

See [the testing plan](../testing.md) for the acceptance criteria for upcoming work.
