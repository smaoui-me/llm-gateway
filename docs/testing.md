# Tests and milestone acceptance

```mermaid
flowchart TD
    Change[Feature change] --> Unit[Small deterministic behavior tests]
    Unit --> API[HTTP tests with a fake LLM]
    API --> Redis[Real Redis and PostgreSQL integration tests]
    Redis --> Eval[Repeatable concurrency and failure evaluation]
    Eval --> Checks{All correctness checks pass?}
    Checks -- No --> Fix[Fix and rerun the affected checks]
    Fix --> Unit
    Checks -- Yes --> Evidence[Save measured results and limitations]
    Evidence --> CI[Commit and repeat checks in CI]
```

Provider calls are mocked by default. Real Redis validates Lua atomicity; real
PostgreSQL validates transaction locking, persistence and accounting. Explicit
but unreachable `TEST_REDIS_URL` or `TEST_DATABASE_URL` fails its integration
suite; omitting a URL skips that suite. CI supplies both. Tests and evaluations
use unique namespaces/team names and remove only their own data.

## Implemented checks

| Area | What must hold | Tests / tool |
| --- | --- | --- |
| Chat and authentication | Correct provider, safe errors, permissions enforced | `tests/integration/`, `tests/unit/` |
| Streaming | Chunks arrive, incomplete streams fail safely, disconnect closes upstream | Streaming tests in both suites |
| Admission order | Invalid or unauthorized requests consume no quota | `test_limit_gate.py` |
| Shared limits | Concurrent clients cannot spend the same capacity twice | `test_redis_limits.py` |
| Recovery | Refill, expiry, Retry-After, isolation, policy conflict and cancellation behave correctly | `test_redis_limits.py`, `test_limits.py` |
| Load correctness | No overshoot, unexpected statuses, or provider calls after denial | `scripts/evaluate_rate_limits.py` |
| Budget ledger | Concurrent reservations, duplicate settlement, over-estimate usage, UTC attribution and abrupt worker death | `test_budget_store.py` |
| Budget transactions | SQL rollback after ledger writes, lost commit acknowledgements, conflicting concurrent settlement and nondefault session isolation | `test_budget_transactions.py` |
| Budget API | JSON/SSE settlement, unknown usage, cancellation, safe outage behavior and team authentication | `test_budget_api.py` |
| Strict failure handling | One provider attempt on errors, deadlines, connection closure and safe logs | `test_resilience.py` |
| Shared circuits | Atomic recovery probe, stale-result fencing, policy conflict and worker coordination | `test_circuit.py` |
| Circuit transitions | Threshold/reset behavior, actual cooldown, key expiry fencing, unused probes, unavailable Redis and protocol upgrades | `test_circuit_transitions.py`; [matrix](evaluations/circuits.md) |
| Budget evaluation | Exact usage, released capacity and retained unknown charges across two apps | `scripts/evaluate_budgets.py` |
| Provider failures | Both providers, transport phases, sanitized headers, request IDs | `test_provider_failures.py`, `test_provider_headers.py`; [review](provider-streaming-review.md) |
| Network streaming | Client disconnect and graceful-server-shutdown cancellation preserve uncertain accounting | `test_network_streaming.py` |
| Distributed traces | Parent context, optional external propagation, sanitized spans, disabled mode | `test_tracing.py`; [configuration](tracing.md) |
| Local network load | Eight synthetic scenarios, latency/error/resource measurements, ledger checks | `scripts/load_gateway.py`; [instructions](load-testing.md) |

See the [recorded rate-limit evaluation](evaluations/rate-limits.md).

## Next milestones: required behavior before completion

These are acceptance criteria for future code, not claims that these features
are already implemented.

| Milestone | Main idea | Required tests and evaluation |
| --- | --- | --- |
| Tracing deployment | Operate the optional instrumentation | Collector deployment, retention/access policies and exporter-outage monitoring |
| Deployment-scale load | Extend the local synthetic evaluation | Multiple gateway workers/hosts, proxy/TLS effects, dependency resource monitoring; report environment before claiming a 5,000-client target |

```mermaid
flowchart LR
    Estimate[Estimated token charge] --> Reserve[Implemented: durable budget reservation]
    Reserve --> Send[Provider request]
    Send -- Usage known --> Settle[Settle actual usage once]
    Send -- Usage unknown --> Hold[Apply explicit conservative policy]
    Settle --> Evidence[Concurrency and failure evidence]
    Hold --> Evidence
```

Keep rate limits and financial accounting separate: a rate bucket regulates
traffic; the PostgreSQL ledger tracks reservations and confirmed token usage.
Free providers exercise the same token-budget lifecycle. Monetary prices and
exact billed cost remain future work. See [manual budget tests](budgets.md).

Automatic retries and provider fallback are excluded by design. See [strict failure handling](resilience.md).
