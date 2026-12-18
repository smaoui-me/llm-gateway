# Provider and streaming review

Scope: Groq/OpenRouter HTTPX adapters, ASGI delivery, request observations, and durable budget cleanup. No automatic retries, provider switching, or replacement streaming architecture.

```mermaid
sequenceDiagram
    participant C as Caller
    participant G as Gateway
    participant B as PostgreSQL
    participant P as Provider
    C->>G: Authenticated request
    G->>G: Permissions, circuit, Redis admission
    G->>B: Reserve estimated tokens
    G->>B: Mark dispatched
    G->>P: One HTTPX attempt
    alt JSON
        P-->>G: Validated response and optional usage
        G->>B: Settle confirmed usage or hold uncertain
        G-->>C: JSON or accounting error
    else SSE
        P-->>G: Headers and incremental chunks
        G-->>C: Validated SSE chunks
        alt Finish reason and DONE
            G->>B: Settle confirmed usage or hold uncertain
            G-->>C: DONE (accounting error first if needed)
        else EOF, timeout, cancellation, disconnect
            G->>P: Close response under cancellation shield
            G->>B: Hold uncertain reservation
            G-->>C: Safe error when connection remains writable
        end
    end
```

## Error contract

| Failure | HTTP before response starts | After SSE headers |
|---|---|---|
| Connect/read/write/pool timeout | 504 `provider_timeout` | Safe SSE error + DONE |
| Connection/protocol interruption | 502 `provider_unavailable` | Safe SSE error + DONE |
| Provider 401/403 | 502 `provider_authentication_failed` | Not applicable |
| Provider 429 | 429 `provider_rate_limited` | Provider error event is `provider_stream_error` |
| Provider 400/404/422 | 400 `provider_rejected_request` | Not applicable |
| Other unsuccessful status | 502 `provider_error` | Not applicable |
| Invalid JSON/SSE/schema/identity | 502 `invalid_provider_response` | Safe SSE error + DONE |
| EOF without valid completion | Not applicable | `incomplete_stream` + DONE |
| Overall deadline | 504 `request_deadline_exceeded` | Safe SSE error + DONE if writable |
| Settlement unavailable | 503 `budget_settlement_pending` | Accounting error + DONE |

An SSE error does **not** turn an already-sent HTTP 200 into 502/504. Clients must inspect events. DONE terminates delivery; it does not imply success if an error preceded it.

Every gateway-generated streaming error now carries the same request ID as `X-Request-ID`. Provider bodies and exception messages are not copied to error responses. `Retry-After` is restricted to a bounded numeric delay or canonical HTTP date. Request IDs and trace IDs are log/span attributes, not Prometheus labels.

## Findings and changes

| Finding | Severity | Evidence and resolution |
|---|---|---|
| Completed responses classified as disconnects | Medium | Deterministic middleware test reproduced it; mark terminal delivery only after successful ASGI send, ignore subsequent disconnect notifications. |
| Streaming errors lacked body request IDs | Low | Header existed, but pre-header JSON and SSE error bodies lacked IDs. Shared safe payload now includes the ID. |
| Arbitrary upstream Retry-After forwarded | Low | A synthetic private string reached the client header. Validate/canonicalize the header; omit invalid values. |

The initial new fault matrix produced **18 failures, 13 passes**. Fixes made all 31 pass. Existing tests already covered fragmented UTF-8, malformed/oversized SSE events, identity changes, error events, incomplete completion, usage normalization, deadline, cancellation, send failures, and settlement failure. Those behaviors were traced rather than assumed absent.

## Ownership and accounting

- One shared HTTPX client per application lifespan; redirects disabled. HTTPX closes buffered JSON responses; streaming response ownership transfers to `ChatStreamingResponse` only after status/content-type checks succeed.
- One timeout setting currently covers HTTPX connect/read/write/pool phases. The request deadline separately bounds generation, including endless heartbeats. It is not an absolute cleanup deadline.
- SSE response owns upstream open/read/close and disconnect watching. Close has a five-second shielded bound; accounting cleanup has a separate ten-second shielded bound. Circuit feedback gets two seconds. A shutdown grace period must accommodate these operations.
- A finish reason alone, or a usage frame without DONE, is insufficient for confirmed completion. Missing/uncertain usage stays held. Confirmed completed usage remains chargeable even if delivery of DONE fails.
- Failed settlement leaves durable state for reconciliation. No automatic release or provider replay occurs.
- Gateway task cancellation is distinct from process termination: graceful shutdown cleanup is tested; hard kills cannot run cleanup and leave durable reservations for operator reconciliation.

## Verification and remaining limits

`test_provider_failures.py` covers both providers and JSON/SSE transport failures, redaction, request IDs, closure, and completion/disconnect classification. `test_network_streaming.py` uses a real Uvicorn listener and PostgreSQL to interrupt a stream by client disconnect or gateway shutdown. Both assert one attempt, upstream closure, and uncertain durable state. Existing budget tests cover settlement before success, settlement failure, and cancelled JSON tasks.

Remaining limitations, not claimed fixed:

- JSON responses are fully buffered without an explicit byte limit. SSE has a per-event bound, not a total-stream byte limit; deadlines constrain duration.
- JSON task cancellation is handled, but the JSON route does not actively watch for client disconnect while awaiting upstream. It may finish and account a request after its caller leaves.
- Unexpected adapter/programming exceptions can abort an SSE connection without a terminal error event. Cleanup still runs; clients must treat missing DONE as failure. Raw exceptions are not exported to tracing.
- A close operation exceeding its shielded bound cannot be proven to have released the underlying socket. No forced cleanup success is reported. Production pool/socket monitoring remains necessary.
- Tests simulate providers; live provider network behavior, reverse-proxy buffering, and forced OS termination require deployment-specific evaluation.
