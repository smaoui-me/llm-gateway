# Tests and milestone acceptance

```mermaid
flowchart TD
    Change[Feature change] --> Unit[Small deterministic behavior tests]
    Unit --> API[HTTP tests with a fake LLM]
    API --> Redis[Real Redis integration tests]
    Redis --> Eval[Repeatable concurrency and failure evaluation]
    Eval --> Checks{All correctness checks pass?}
    Checks -- No --> Fix[Fix and rerun the affected checks]
    Fix --> Unit
    Checks -- Yes --> Evidence[Save measured results and limitations]
    Evidence --> CI[Commit and repeat checks in CI]
```

Provider calls are mocked by default. Real Redis is required to validate Lua
atomicity. An explicit but unreachable `TEST_REDIS_URL` fails the integration
tests; omitting it skips them. CI always supplies it. Tests and evaluations use
unique key namespaces and remove only their own keys.

## Implemented checks

| Area | What must hold | Tests / tool |
| --- | --- | --- |
| Chat and authentication | Correct provider, safe errors, permissions enforced | `tests/integration/`, `tests/unit/` |
| Streaming | Chunks arrive, incomplete streams fail safely, disconnect closes upstream | Streaming tests in both suites |
| Admission order | Invalid or unauthorized requests consume no quota | `test_limit_gate.py` |
| Shared limits | Concurrent clients cannot spend the same capacity twice | `test_redis_limits.py` |
| Recovery | Refill, expiry, Retry-After, isolation, policy conflict and cancellation behave correctly | `test_redis_limits.py`, `test_limits.py` |
| Load correctness | No overshoot, unexpected statuses, or provider calls after denial | `scripts/evaluate_rate_limits.py` |

See the [recorded rate-limit evaluation](evaluations/rate-limits.md).

## Next milestones: required behavior before completion

These are acceptance criteria for future code, not claims that these features
are already implemented.

| Milestone | Main idea | Required tests and evaluation |
| --- | --- | --- |
| Budget reservations and settlement | Set capacity aside before sending, then settle known usage | Concurrent reservations stay within budget; duplicate settlement has no effect; unused capacity is released exactly once; missing usage, provider failure and interrupted streams follow an explicit conservative policy; recovery cannot release an active reservation |
| Retries and fallback | Try another permitted provider when safe | Retry only eligible failures within a deadline; honor Retry-After; never mix answers after streaming starts; cancellation prevents more attempts; fallback obeys team permissions and budget |
| Circuit breakers | Give failing providers time to recover | Open after configured failures; allow bounded recovery probes across workers; avoid probe stampedes; recover on success; cancellation is not counted as provider failure |
| Observability | Explain latency, usage, and failures | Metrics reconcile with request outcomes; bounded labels; missing usage remains unknown; logs/traces contain no credentials or prompt text; trace context survives fallback |
| Network load and outages | Measure the whole deployed gateway | Multiple worker processes; healthy and degraded Redis/provider scenarios; streaming cancellation; latency percentiles and error counts; report achieved throughput and test environment before claiming the 5,000-client target |

```mermaid
flowchart LR
    Estimate[Current estimated token charge] --> Reserve[Next: budget reservation]
    Reserve --> Send[Provider request]
    Send -- Usage known --> Settle[Settle actual usage once]
    Send -- Usage unknown --> Hold[Apply explicit conservative policy]
    Settle --> Evidence[Concurrency and failure evidence]
    Hold --> Evidence
```

Keep rate limits and financial accounting separate: a rate bucket regulates
traffic; a budget ledger tracks reservations and actual charges. Free providers
can exercise the same reservation lifecycle with token budgets or configured
zero prices. Exact billed cost still depends on provider usage and pricing data.
