# Implementation roadmap

- [x] Foundation: Git, Python package, FastAPI bootstrap, health, baseline metrics,
      Docker Compose configuration, smoke tests, and CI.
- [ ] Phase 1: normalized schemas and provider interface; mock adapter first;
      OpenAI/Anthropic/Ollama adapters; team authentication; model permissions;
      routing; streaming cancellation; configurable request enrichment.
- [ ] Phase 2: atomic Redis request/token buckets; Retry-After responses; budget
      reservations and settlement; priority scheduling; authenticated admin API;
      policy hot reload, audit logs, and threshold warnings.
- [ ] Phase 3: provider/model health history; retry classification and backoff;
      tier fallback chains; distributed circuit breaker and half-open probes.
- [ ] Phase 4: OpenTelemetry traces; request, cost, token, and resilience metrics;
      three Grafana dashboards; actionable alert rules and Slack integration.
- [ ] Phase 5: mock provider service; demo team setup; concurrency, streaming,
      failover and budget integration tests; repeatable 5,000-client load test.
- [ ] Phase 6: measured reliability/performance report and a short recorded demo.

First milestone: one authenticated non-streaming request through a mock adapter,
with a normalized response and tests, before adding real provider credentials.
