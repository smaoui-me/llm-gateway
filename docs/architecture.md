# How the gateway works

## A request today

```mermaid
flowchart TD
    A[Your app sends a message and team key] --> B{Valid team key?}
    B -- No --> C[401: access denied]
    B -- No teams configured --> D[503: configure teams first]
    B -- Yes --> E[Choose requested provider or configured default]
    E --> F{Team allowed to use provider?}
    F -- No --> G[403: provider forbidden]
    F -- Yes --> H{Configured model matches?}
    H -- No --> I[400: unsupported model]
    H -- Yes --> Circuit{Optional Redis circuit permits request?}
    Circuit -- No --> CircuitError[503: explicit error before reservation]
    Circuit -- Yes or disabled --> Limits{Redis admission allowed?}
    Limits -- No --> RateError[429 or 503 before provider work]
    Limits -- Yes or disabled --> Budget{PostgreSQL budget reservation if configured}
    Budget -- Exhausted or unavailable --> BudgetError[429 or 503 before provider work]
    Budget -- Reserved or not configured --> J{Provider}
    J -- groq --> K[Groq adapter]
    J -- openrouter --> L[OpenRouter adapter]
    K --> M[Shared HTTP transport]
    L --> M
    M --> N[Provider reply]
    N --> Settle[Settle confirmed usage; retain unknown charges]
    Settle --> O[Same response format: text, actual model, token usage]
    O --> P[Your app]
```

## Two response modes

```mermaid
flowchart TD
    Request[Authenticated and permitted request] --> Mode{stream?}
    Mode -- false --> Full[Wait for full JSON reply]
    Full --> JSON[Return text and usage together]
    Mode -- true --> Open[Open one upstream connection]
    Open --> Chunks[Send SSE chunks as they arrive]
    Chunks --> Usage[Forward final usage when provided]
    Usage --> Done[Send DONE and close upstream]
    Chunks -- Client disconnects --> Cancel[Cancel read and close upstream]
    Chunks -- Provider fails or deadline expires --> Error[Safe SSE error then DONE]
```

See [streaming diagrams and walkthrough](streaming.md) for errors, cancellation,
usage accounting, and a terminal demo.

`provider` chooses the upstream. `model` is optional and must match that upstream's
configured model. OpenRouter may serve a different free model; the response records
that actual model. `X-Gateway-Provider` identifies the selected upstream.

## Who owns each key?

```mermaid
flowchart LR
    Client[Your app: team key] --> Auth[Gateway: SHA-256 key hash and permissions]
    Auth --> G[Groq adapter]
    Auth --> O[OpenRouter adapter]
    Env[Server .env: provider secrets] --> G
    Env --> O
    G --> GA[Groq API]
    O --> OA[OpenRouter API]
```

Team keys are random tokens. The server checks their hashes. The demo script keeps
one client key in ignored `.env` for local testing; do not commit it.

Development authentication stores team key hashes in `GATEWAY_TEAMS`; rotating
those keys requires updating configuration and restarting every instance.
Staging uses PostgreSQL credential lookup with expiry and revocation on every
request. Database failure returns 503 without switching authentication modes.
See [staging and operator access](staging.md). The diagram below shows the
static development mode.

```mermaid
flowchart LR
    Team[Team key] --> Hash[SHA-256 digest]
    Hash --> Match{Matches configured team hash?}
    Match -->|Yes| Permissions[Check provider permission]
    Match -->|No| Denied[401]
    Permissions --> Budget[Optional PostgreSQL token budget]
```

## Code map

```mermaid
flowchart LR
    API[api/chat.py: HTTP endpoint] --> Auth[core/auth.py: identify team]
    API --> Route[routing/router.py: check permission and choose provider]
    Route --> Interface[providers/base.py: shared interface]
    Interface --> Groq[providers/groq.py]
    Interface --> OR[providers/openrouter.py]
    Groq --> HTTP[providers/compatible.py: HTTP and safe errors]
    OR --> HTTP
    HTTP --> Schema[schemas/chat.py: validate response]
    Settings[core/settings.py: env and team policies] --> Auth
    Settings --> Route
```

## One shared connection pool

```mermaid
sequenceDiagram
    participant App as Gateway
    participant Pool as HTTP client
    participant API as Selected provider
    App->>Pool: Create at startup
    loop Each authenticated, permitted request
        App->>Pool: Send one request
        Pool->>API: Provider key + configured model + messages
        API-->>Pool: Response or error
        Pool-->>App: Validated response or sanitized error
    end
    App->>Pool: Close at shutdown
```

## Errors

```mermaid
flowchart LR
    Error[Problem] --> Key[Missing provider key: 503]
    Error --> Auth[Provider rejects server key: 502]
    Error --> Limit[Provider rate limit: 429 + Retry-After]
    Error --> Timeout[Timeout: 504]
    Error --> Network[Network, server or malformed reply: 502]
    Error --> Input[Invalid client fields: 422]
```

There is one upstream attempt per request. Team config loads at startup; restart
after edits. Health and metrics remain unauthenticated local endpoints.

## Still to build

```mermaid
flowchart LR
    Team[Team identity: done] --> Rate[Redis admission limits: done]
    Rate --> Budget[PostgreSQL token reservations and settlement: done]
    Budget --> Resilience[Done: deadlines and distributed circuits]
    Resilience --> Observe[Done: request IDs, metrics and readiness]
    Observe --> Next[Next: distributed traces and network load evaluation]
```

Budget transactions and operator reconciliation are implemented. See
[budgets and manual testing](budgets.md). The gateway makes exactly one selected-provider attempt: no retries or provider
switching. See [failure handling and manual tests](resilience.md). Unknown usage
remains held. Policy administration audit logs and distributed traces are future work.
