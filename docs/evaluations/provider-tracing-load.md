# Provider, tracing and load evaluation

Final regression: **292 passed, 0 skipped, 2 dependency deprecation warnings in 53.59 seconds**. Ruff lint passed and all 98 Python files passed formatting checks. PostgreSQL tests used a disposable child database; Redis tests used isolated namespaces. No live provider calls were made. Warnings concern FastAPI's OpenTelemetry logs import and Starlette's HTTPX TestClient integration.

Measured locally on 2026-12-18 with Python 3.14.0, Windows, PostgreSQL 17 and Redis 7 in isolated Docker containers. Synthetic provider only; single gateway worker, loopback HTTP. This is a correctness smoke evaluation, not a production capacity claim.

Command: `python -m scripts.load_gateway --scenario all --requests 12 --concurrency 4 --output artifacts/load-smoke.json`.

| Scenario / concurrency | Requests | RPS | p50 ms | p95 ms | p99 ms | Errors | Held tokens | Consumed tokens |
|---|---:|---:|---:|---:|---:|---|---:|---:|
| normal / 4 | 12 | 6.29 | 196.5 | 525.3 | 525.3 | none | 0 | 60 |
| ramp / 1 | 12 | 4.60 | 121.0 | 278.7 | 278.7 | none | 0 | 180 |
| ramp / 4 | 12 | 7.75 | 198.3 | 373.3 | 373.3 | none | 0 | 180 |
| ramp / 8 | 12 | 8.82 | 393.4 | 486.0 | 486.0 | none | 0 | 180 |
| budget / 4 | 12 | 9.20 | 133.8 | 343.6 | 343.6 | {'team_budget_exhausted': 7} | 0 | 25 |
| latency / 4 | 12 | 5.90 | 380.3 | 601.3 | 601.3 | none | 0 | 60 |
| failures / 4 | 12 | 8.93 | 186.3 | 354.3 | 354.3 | {'provider_error': 4} | 176 | 40 |
| streaming / 4 | 12 | 6.43 | 336.9 | 459.7 | 459.7 | {'incomplete_stream': 3} | 132 | 45 |
| redis-outage / 4 | 12 | 7.74 | 238.4 | 316.4 | 316.4 | {'rate_limiter_unavailable': 12} | 0 | 0 |
| postgres-contention / 4 | 12 | 3.90 | 187.8 | 1859.8 | 1859.8 | none | 0 | 60 |

Ramp budget values are cumulative across its three stages. All eight scenarios passed account/reservation consistency, known usage, configured budget and one-attempt checks. Expected error classification was also verified against this saved report after adding the runner's explicit unexpected-error exit check.

The budget scenario rejected concurrent estimates even though its final consumption remained below 100; held capacity during concurrent requests explains this. It does not mean the gateway can safely admit based only on final consumption.

The PostgreSQL lock delayed requests but did not cause errors in this smoke run. Increase `--lock-seconds` to exercise lock-timeout errors; no timeout failure is claimed from this run.

SSE interruption produced 3 `incomplete_stream` errors out of 12 HTTP-200 responses, retaining 132 estimated tokens. Provider 503 failures produced 4 gateway errors, retaining 176 estimated tokens. Redis outage produced 12 gateway 503s and zero provider attempts.

Gateway/mock CPU seconds and sampled peak RSS are recorded per scenario in the local JSON artifact. The artifact is ignored by Git. Dependency container resources and production traffic were not measured. Latency numbers include failures; tiny samples make p95/p99 coincide.

See [execution instructions](../load-testing.md), [provider/SSE findings](../provider-streaming-review.md), and [tracing design](../tracing.md).
