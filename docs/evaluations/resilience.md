# Strict failure handling evaluation — December 17, 2026

The gateway makes at most one attempt to the selected provider. No automatic
retry, provider switch, or alternate accounting store is implemented.

| Validation | Result |
| --- | --- |
| Windows / Python 3.14 | 192 passed, zero failures or skips; 30.25 seconds |
| Built Linux container / Python 3.12 | 192 passed, zero failures or skips; 25.89 seconds |
| Ruff lint and format | Passed |
| Docker image | Built successfully; installed package used in Linux tests, including Lua resource |
| Live provider calls | None; failure responses controlled in test code only |
| Dependencies | Real Redis and PostgreSQL; dedicated test database and isolated test keys |

The first Linux test invocation omitted the manual-client scripts mount: 188
tests passed and four could not locate their script fixture. The corrected test
invocation mounted scripts read-only and the complete suite passed.

```mermaid
flowchart LR
    A[Two independent Redis clients] --> B[100 simultaneous recovery admissions]
    B --> C[Exactly one probe admitted]
    C --> D[Successful probe closes circuit]
    Old[Late result from an older request] --> Fence[Ignored by epoch fencing]
```

The tests also verify explicit provider errors across JSON/streaming and both
providers; generation cancellation before response headers; endless heartbeat
streams; connection closure; unknown token reservations remaining held; open
circuits preventing reservations; unavailable Redis rejecting admission; stale
probe results; expired probe leases; policy conflicts; and credential/prompt
redaction in application logs and metrics.

Client cancellation and slow delivery do not count as provider failures.
Circuit feedback errors are logged and counted without replaying provider work.
Streaming HTTP 200 responses with error events count as error outcomes.

These are correctness checks, not production capacity or latency benchmarks.
The circuit concurrency check uses independent clients in one process; network
load across worker processes remains a separate milestone. Dependencies are
version-bounded rather than locked. One upstream Starlette TestClient deprecation
warning appeared on both platforms. GitHub CI has not run for this local change.

Machine-readable summary: [2026-12-17-resilience.json](2026-12-17-resilience.json).
Local JUnit reports: `artifacts/resilience-tests.xml` and
`artifacts/resilience-linux.xml`. CI now publishes per-Python JUnit reports.
See [manual steps and test commands](../resilience.md).
