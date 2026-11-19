# Architecture

Planned flow: HTTP request -> team authentication -> policy/enrichment -> rate
and budget reservation -> tier routing -> retry/circuit breaker -> provider
adapter -> normalized response or streaming events -> usage settlement.

Current flow: POST /v1/chat/completions -> text request validation -> configured
Groq model -> async HTTP call -> normalized response with usage. A lifespan-owned
HTTP client is shared across requests. Errors are sanitized; rate-limit responses
preserve Retry-After. No retries, authentication, or streaming are implemented yet.
Health, OpenAPI docs, and baseline Prometheus metrics remain available without a key.
Groq is the first upstream; OpenRouter (openrouter/free) is the planned second one.
Other domain packages are boundaries for future work.

Keep provider-specific HTTP formats in `providers`, normalized types in
`schemas`, and HTTP concerns in `api`. Routing chooses candidates; resilience
decides whether a candidate can be attempted. Policies describe team access;
limits enforce it atomically with Redis. Use application lifespan to own shared
HTTP/Redis clients when these integrations are introduced.

## Decisions to preserve during implementation

- Validate a full YAML snapshot before atomically swapping policy versions.
- Store team key hashes or secret references; never log credentials.
- Reserve estimated budget before dispatch and settle actual usage afterward;
  concurrent requests must not independently spend the same remaining budget.
- Bound retries with a total request deadline and honor Retry-After.
- Never restart or fall back after streaming output has reached the caller.
- Do not log prompts/responses by default; explicitly configure retention and redaction.
- Avoid request IDs, prompts, and unbounded labels in Prometheus metrics.
- Protect admin endpoints separately and audit policy changes.

The modular router layout follows the [FastAPI application structure guide](https://fastapi.tiangolo.com/tutorial/bigger-applications/).
