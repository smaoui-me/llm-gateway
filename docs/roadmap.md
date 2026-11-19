# Implementation roadmap

- [x] Foundation: Git, Python package, FastAPI bootstrap, health, baseline metrics,
      Docker Compose configuration, smoke tests, and CI.
- [x] First request: non-streaming Groq endpoint, text schemas, safe errors,
      token usage, simulated upstream tests, and an opt-in live smoke script.
- [ ] Phase 1: common provider interface; OpenRouter adapter and local mocks;
      team authentication; model permissions;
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

Next milestone: add OpenRouter behind a common provider interface, then team
authentication and configurable routing. Keep live calls opt-in and use mocks in CI.
