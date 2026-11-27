# Build roadmap

Green = implemented. Yellow = next. Gray = planned.

```mermaid
flowchart TD
    A[Foundation: FastAPI, Git, CI, Docker config] --> B[Groq text chat and error handling]
    B --> C[OpenRouter, shared interface, team keys and permissions]
    C --> D[Streaming and disconnect handling]
    D --> E[Redis request and token limits]
    E --> F[Budget reservations and usage settlement]
    F --> G[Retries, fallback and circuit breakers]
    G --> H[Traces, Grafana dashboards and alerts]
    H --> I[Mock outage service and load tests]
    I --> J[Measured results and portfolio demo]
    classDef done fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef next fill:#fef3c7,stroke:#b45309,color:#78350f
    classDef later fill:#f1f5f9,stroke:#64748b,color:#0f172a
    class A,B,C,D,E,F done
    class G next
    class H,I,J later
```

## Why each stage matters

```mermaid
flowchart LR
    Stream[Streaming] --> Fast[Show words as they arrive]
    Limits[Rate limits] --> Fair[Keep one team from using all capacity]
    Budget[Budgets] --> Spend[Control spending even with concurrent requests]
    Recovery[Fallback] --> Reliable[Keep working when a provider fails]
    Traces[Observability] --> Explain[See where time and money went]
    Tests[Load and outage tests] --> Evidence[Prove behavior with repeatable results]
```

## How we test

```mermaid
flowchart LR
    Change[Code change] --> Local[Mock HTTP tests: no API credits]
    Local --> Redis[Real Redis tests and concurrency evaluation]
    Redis --> CI[Lint, format and CI checks]
    CI --> Live[Optional small live test per provider]
    Live --> Review[Review results]
```

Policy enrichment, hot reload, admin audit logs, and priority scheduling remain
planned. Current routing selects one configured model per provider; no automatic
fallback yet. The 5,000-client target is a future measurement, not a current claim.

Streaming is implemented for both providers, with usage summaries, error events,
and upstream cleanup on disconnect. See [the streaming guide](streaming.md).

Redis admission limits and a two-instance evaluation are implemented. Token
charges currently use estimates without refunds. Separate PostgreSQL daily token
budgets now reserve capacity and settle confirmed usage; unknown usage stays held
for explicit reconciliation. See [budget diagrams and testing walkthrough](budgets.md).
Monetary accounting remains future work. Next: bounded retries and permitted-provider
fallback, preserving budget accounting for every potentially billable attempt.

See [test coverage and future milestone acceptance criteria](testing.md) for
the checks each stage must satisfy.
