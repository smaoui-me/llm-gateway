# Optional distributed tracing

Manual OpenTelemetry instrumentation complements existing Prometheus metrics and structured logs. It does not instrument SQL, capture HTTP bodies/headers, or install global auto-instrumentation.

```mermaid
flowchart TD
    R[Incoming request: SERVER span] --> A[Authentication]
    R --> C[Circuit admission]
    R --> L[Redis admission]
    R --> B[Budget reservation and dispatch]
    R --> P[Provider request: CLIENT span]
    R --> S[Streaming lifetime including cleanup]
    S --> H[Provider stream headers: CLIENT span]
    S --> U[Usage settlement]
    R --> U
    R --> O[OTLP HTTP collector]
```

## Enable

Install the optional dependencies into the environment/image running the gateway:

```powershell
.\.venv\Scripts\python.exe -m pip install -e '.[dev,tracing]'
$env:GATEWAY_TRACING_ENABLED = 'true'
$env:GATEWAY_TRACING_ENDPOINT = 'http://127.0.0.1:4318/v1/traces'
$env:GATEWAY_TRACING_SERVICE_NAME = 'llm-gateway-staging'
$env:GATEWAY_TRACING_SAMPLE_RATIO = '0.1'
$env:GATEWAY_TRACING_PROPAGATE_TO_PROVIDER = 'false'
```

The endpoint must be an explicitly configured **OTLP HTTP traces endpoint**. No collector/backend is deployed by this change. Supply one before enabling export; use TLS and access controls outside a local environment. The standard SDK/exporter provides batching and export handling; this has no effect on the one-attempt model-provider policy.

The application owns its tracer provider and closes it after the other lifespan resources. Export runs through a bounded batch queue (512 spans, batches of 128), with a two-second exporter timeout. Export shutdown runs in a worker thread. Export failure does not replay application operations or change token accounting; telemetry may be lost when the collector is unavailable or the queue is full.

## Context and data rules

- Accept only incoming W3C `traceparent`; ignore baggage and tracestate. Invalid context starts a new trace. Do not use trace context as authentication.
- Root sampling is configurable; parent-based sampling respects the incoming sampled flag. A public ingress should enforce trusted sampling/context policy if callers must not control trace volume.
- Third-party provider propagation defaults off. When explicitly enabled, forward only traceparent for the provider CLIENT span.
- Allowlisted attributes: route template, HTTP status, gateway request ID, selected provider, attempt count, outcome, safe error code, cancellation/aborted flags. No URL/query, credentials, prompts, answers, SQL, raw exceptions or stack traces.
- Existing request logs gain `trace_id`; HTTP `X-Request-ID` remains unchanged. Existing Prometheus labels and metrics are unchanged.
- Tracing defaults off and can run without the optional SDK installed. Enabling tracing without its dependencies or endpoint is a configuration error, not a silent fallback.

Tests use an in-memory exporter and verify parent linkage, provider propagation opt-in, disabled behavior, error status, invalid context, and sensitive-data exclusion. No collector is required for these tests.

References: [OpenTelemetry Python instrumentation](https://opentelemetry.io/docs/languages/python/instrumentation/) and [exporters](https://opentelemetry.io/docs/languages/python/exporters/).
