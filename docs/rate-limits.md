# Rate limits: share capacity fairly

## One admission decision before any provider work

```mermaid
flowchart TD
    Client[Team key and chat request] --> Validate[Validate input, permission and model]
    Validate --> Enabled{Rate limits enabled?}
    Enabled -- No --> Send[Send to selected provider]
    Enabled -- Yes --> Estimate[Estimate prompt tokens plus output cap]
    Estimate --> Fits{Fits token burst capacity?}
    Fits -- No --> Large[413: reduce prompt or output limit]
    Fits -- Yes --> Redis[Redis atomically refills and checks both buckets]
    Redis -- Both have room --> Charge[Deduct one request and estimated tokens]
    Charge --> Send
    Redis -- Either is empty --> Deny[429 and Retry-After; no provider call]
    Redis -- Unavailable --> Closed[503; no provider call]
    Send --> Reply[JSON response or SSE stream]
```

## Two refillable buckets per team

```mermaid
flowchart LR
    RPM[requests_per_minute] --> RB[Request bucket: request_burst capacity]
    TPM[tokens_per_minute] --> TB[Estimated-token bucket: token_burst capacity]
    RB --> Decision{Both sufficient?}
    TB --> Decision
    Decision -- Yes --> Deduct[Deduct both together]
    Decision -- No --> Keep[Deduct neither]
```

Rate is the refill speed; burst is the most capacity a team can save. A 60/minute
rate with burst 10 allows ten immediate requests, then about one per second.
This is a token bucket, not a strict rolling-minute count.

## Shared state across gateway processes

```mermaid
flowchart TD
    A[Gateway instance A] --> PoolA[Bounded Redis connection pool]
    B[Gateway instance B] --> PoolB[Bounded Redis connection pool]
    PoolA --> Lua[One Lua operation in Redis]
    PoolB --> Lua
    Lua --> Time[Use Redis time, not worker clocks]
    Time --> State[Shared buckets keyed by team]
```

Each worker has a fair admission queue and bounded pool (32 connections by default). It waits for a free
connection up to the configured timeout. Network errors are not retried: after
an ambiguous timeout the request may already have consumed capacity. The gateway
fails closed with 503; it never sends the request to the LLM in that case.

## Enable locally

```powershell
docker compose up -d redis
```

Set these in `.env`, then restart the gateway:

```dotenv
GATEWAY_RATE_LIMIT_ENABLED=true
GATEWAY_REDIS_URL=redis://127.0.0.1:6379/0
GATEWAY_REDIS_TIMEOUT_SECONDS=1
```

The flag defaults to false for compatibility with existing local setups. Docker
Compose enables it and uses `redis://redis:6379/0` inside the container network.

Each entry in `GATEWAY_TEAMS` may include `limits`:

```json
{
  "demo": {
    "api_key_sha256": "<existing team key hash>",
    "allowed_providers": ["groq", "openrouter"],
    "limits": {
      "requests_per_minute": 60,
      "request_burst": 60,
      "tokens_per_minute": 10000,
      "token_burst": 10000
    }
  }
}
```

These values are also the defaults when `limits` is omitted. All providers share
the team's buckets. Changing providers or rotating the team key does not reset
the quota. Use the same namespace and policy on every gateway instance.

If a policy changes while its old bucket exists, the limiter returns 503 with
`rate_limit_policy_conflict`. Stop traffic for that team, update all instances,
and allow the old key to expire before resuming. Idle expiry is twice the time
needed to refill both old buckets. Hot reload and controlled migration come later.

## What the token charge means

```mermaid
flowchart LR
    Input[UTF-8 message bytes plus framing allowance] --> Sum[Estimated admission charge]
    Output[max_completion_tokens] --> Sum
    Sum --> Deduct[Deduct before provider dispatch]
    Deduct --> End[No refund in this milestone]
    Actual[Actual usage from provider] --> Budget[Separate PostgreSQL budget settlement]
```

The estimate is 8 + sum(message UTF-8 bytes + 16) + max_completion_tokens. It is
deliberately conservative for ordinary text, but is not an exact tokenizer or a
guaranteed upper bound for every provider's hidden framing. This controls estimated
token admission, not exact billed tokens. Accepted calls retain their charge even
if the provider fails, the stream is cancelled, or fewer output tokens are used.
Failed authentication, schema validation, permissions, model checks, and oversized
requests do not consume quota.

## Response headers

| Header | Meaning |
| --- | --- |
| `X-RateLimit-Limit-Requests` | Request burst capacity |
| `X-RateLimit-Limit-Tokens` | Estimated-token burst capacity |
| `X-RateLimit-Remaining-Requests` | Whole requests left at decision time |
| `X-RateLimit-Remaining-Tokens` | Whole estimated tokens left at decision time |
| `X-RateLimit-Requested-Tokens` | Charge for this request |
| `Retry-After` | Rounded-up seconds to wait after 429; another request can spend the refill first |

Headers appear on admitted replies and limit rejections. A rejection happens
before streaming headers, so it remains a normal JSON error. Redis restart, key
eviction, or lost data can reset quota; this local stack is not durable financial
accounting. Configure persistence and no-eviction behavior for deployment.

## Reproduce tests and evaluation

```powershell
$env:TEST_REDIS_URL = 'redis://127.0.0.1:6379/0'
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts/evaluate_rate_limits.py --requests 5000 --concurrency 200
```

```mermaid
flowchart LR
    Tests[Tests] --> Atomic[300 calls through two independent Redis clients]
    Tests --> Behavior[Refill, expiry, isolation, Retry-After and safe failures]
    Tests --> Gate[JSON and streaming rejected before provider]
    Eval[Evaluation] --> Workers[Two gateway instances, shared Redis]
    Workers --> Load[5000 requests per scenario, 200 in flight]
    Load --> Report[JSON report: admissions, failures, latency and pass/fail checks]
```

The evaluation uses a fake LLM and real Redis; no provider credits are used. It
runs separate request-bound and token-bound scenarios, removes only its own unique
Redis keys, and exits nonzero if its checks fail. Latency covers an in-process
ASGI request with Redis; it is not a production or full-network throughput claim.
`artifacts/rate-limits.json` contains the full report. See the
[recorded results and limitations](evaluations/rate-limits.md). CI runs a smaller evaluation
and uploads that artifact. Without `TEST_REDIS_URL`, Redis integration tests skip;
CI always sets it, and a configured but unreachable Redis fails the tests.

Design reference: [Redis atomic token buckets](https://redis.io/docs/latest/develop/use-cases/rate-limiter/redis-py/).
