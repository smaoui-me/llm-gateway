# Architecture

Planned flow: HTTP request -> team authentication -> policy/enrichment -> rate
and budget reservation -> tier routing -> retry/circuit breaker -> provider
adapter -> normalized response or streaming events -> usage settlement.

The current implementation only provides application configuration, liveness,
OpenAPI docs, and baseline Prometheus metrics. Domain packages are boundaries
for future work, not implemented services.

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
