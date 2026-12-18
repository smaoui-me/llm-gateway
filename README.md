# LLM Gateway

A foundation for a multi-provider LLM API gateway with per-team rate limits,
budgets, explicit failure handling, and unified observability. Python 3.11+ and FastAPI.

**Status: authenticated chat, streaming, budgets, deadlines and circuit breakers.** Groq and OpenRouter share one
endpoint with team permissions, routing, and optional Redis admission limits.
Optional PostgreSQL daily token budgets reserve and settle usage. Generation deadlines,
Redis circuit breakers, request IDs, Prometheus metrics and readiness checks are implemented.
Each request makes at most one provider attempt. Automatic retries and fallback are excluded.
See [failure handling and manual tests](docs/resilience.md).

**Release status:** locally tested development/staging candidate, not production-ready hosting.
Runtime dependencies are hash-locked; container/CI release checks and optional tracing are implemented.
See the [release runbook and outstanding production gates](docs/release.md).

```mermaid
flowchart LR
    App[Your app + team key] --> Gateway[Gateway: authenticate and route]
    Gateway --> Groq[Groq]
    Gateway --> OpenRouter[OpenRouter free router]
    Groq --> Reply[Text + model + token usage]
    OpenRouter --> Reply
```

See the visual [architecture](docs/architecture.md) and [roadmap](docs/roadmap.md).
Use Markdown preview in your editor, or GitHub, to view the Mermaid diagrams.

## Local development (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e '.[dev,tracing,load]'
# First setup only: preserve .env if you already configured credentials.
if (!(Test-Path .env)) { Copy-Item .env.example .env }
.\.venv\Scripts\python.exe scripts/setup_demo_team.py
.\.venv\Scripts\python.exe -m uvicorn llm_gateway.main:app --reload
```

Open http://localhost:8000/docs, http://localhost:8000/healthz, or
http://localhost:8000/metrics/. Health and metrics need no credentials or Redis.
On macOS/Linux use `.venv/bin/python` and `cp` instead.

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
```

## Local infrastructure

Compose passes team policies and provider credentials from `.env` to the gateway,
enables rate limits, and connects it to Redis. The demo client key stays outside
the container. Configure `.env` before starting the stack.

```powershell
docker compose up --build -d
docker compose down
```

Services: gateway on 8000, Redis on 6379, Prometheus on 9090, Grafana on 3000.
PostgreSQL runs on 5432 with a persistent volume; a migration service prepares
the budget schema before the containerized gateway starts.
Grafana starts with its default local login `admin` / `admin` and prompts for a
password change. Prometheus is provisioned as its data source. Redis is available
for per-team request and estimated-token admission limits. Ports bind to loopback;
this configuration is for local development. Grafana data persists in a volume.

## Structure

```text
src/llm_gateway/
  api/             HTTP endpoints
  core/            Settings and shared concerns
  schemas/         Unified request/response contracts
  providers/       Provider adapters
  policies/        Team permissions and enrichment
  routing/         Explicit provider selection and permissions
  limits/          Redis rate admission
  budgets/         PostgreSQL token reservations, settlement and migrations
  resilience/      Distributed circuit admission
  observability/   Request IDs, metrics, and structured logging
config/            Example policy design (not loaded yet)
infra/             Prometheus and Grafana configuration
tests/             Unit, integration, and load-test locations
docs/              Architecture and implementation roadmap
.github/workflows/ CI checks
```

Start with [the roadmap](docs/roadmap.md) and [architecture](docs/architecture.md).
Dependency ranges live in `pyproject.toml`; `uv.lock` and hashed `requirements/` exports fix release versions.
Docker and CI use the locked versions. Follow the [release verification commands](docs/release.md)
to reproduce those installs; the editable local setup above remains a development convenience.
Never commit `.env` files or provider/team keys. This Compose stack is local development infrastructure.

## Test chat

The setup script adds a random `GATEWAY_DEMO_API_KEY` and a `GATEWAY_TEAMS` JSON
policy to ignored `.env`. Existing team settings and provider keys are preserved.
Use the demo key in Swagger's **Authorize** button at http://localhost:8000/docs.

```json
{
  "provider": "openrouter",
  "messages": [{"role": "user", "content": "Reply with: API works"}],
  "max_completion_tokens": 256
}
```

Choose `groq` or `openrouter`; omit `provider` to use `GATEWAY_DEFAULT_PROVIDER`
(default `groq`). Omit `model` to use that provider's configured model. Only the
configured model is allowed. Send `Authorization: Bearer <team-key>` on requests.
The response's `model` is the actual served model; `X-Gateway-Provider` is the
selected upstream. This is text-only chat with one choice; add `"stream": true`
for SSE output. See [the streaming guide and diagrams](docs/streaming.md).

```powershell
# Each command makes one real request through the authenticated gateway endpoint.
.\.venv\Scripts\python.exe scripts/smoke_groq.py --provider groq
.\.venv\Scripts\python.exe scripts/smoke_groq.py --provider openrouter
```

The smoke script runs the real ASGI app in-process; it does not require a running
server. Use Swagger to exercise the server over HTTP. `max_completion_tokens`
includes reasoning tokens: an exhausted limit can produce no visible answer.

## Team configuration

`GATEWAY_TEAMS` is a JSON object mapping team names to policies:

```json
{
  "demo": {
    "api_key_sha256": "<64-character SHA-256 hash of a random team key>",
    "allowed_providers": ["groq", "openrouter"]
  }
}
```

Restart after configuration changes. Missing or invalid client keys return 401;
forbidden providers return 403. No configured teams returns 503 (access stays
closed). Health and metrics remain public local endpoints. Provider secrets never
serve as team credentials. Compose passes `GATEWAY_TEAMS` and provider settings
into the container; the demo client key stays local.

Both adapters use [chat completions](https://openrouter.ai/docs/api/api-reference/chat/send-chat-completion-request).
Requests support text messages, `temperature` (0?2), and `max_completion_tokens`
(1?8192, default 512). Unsupported fields return 422; streaming is supported. Provider error
bodies are sanitized. See the architecture diagram for error codes. The default
provider HTTP timeout is 60 seconds per operation; set
`GATEWAY_PROVIDER_TIMEOUT_SECONDS` to adjust it. No automatic retries or fallback. A separate generation deadline defaults to 90 seconds.

## Watch a streamed answer

With the gateway running, use a second terminal:

```powershell
.\.venv\Scripts\python.exe scripts/stream_chat.py --provider groq
.\.venv\Scripts\python.exe scripts/stream_chat.py --provider openrouter
```

Text prints as it arrives. Ctrl+C disconnects and the gateway closes the upstream
connection. Final usage is forwarded when available; missing usage remains unknown.
After headers are sent, failures appear as SSE error events with HTTP 200. Clients
must check for errors before treating DONE as a successful generation.

## Redis limits and evaluation

```powershell
docker compose up -d redis
$env:TEST_REDIS_URL = 'redis://127.0.0.1:6379/0'
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts/evaluate_rate_limits.py --requests 5000 --concurrency 200
```

Set `GATEWAY_RATE_LIMIT_ENABLED=true` in `.env` and restart to enforce limits
on local chat requests. Defaults: 60 requests and 10,000 estimated tokens of burst
capacity, refilling at those rates per minute. Token charges reserve the prompt
estimate plus maximum output and are not refunded yet.

See [rate-limit diagrams, setup, and evaluation](docs/rate-limits.md). Evaluation
uses real Redis and a mock provider, writes `artifacts/rate-limits.json`, and exits
nonzero on failed correctness checks. CI runs real Redis tests and uploads reports.
See [measured results](docs/evaluations/rate-limits.md) and
[acceptance criteria for upcoming milestones](docs/testing.md).

## Daily token budgets

See [budget diagrams and the detailed test walkthrough](docs/budgets.md) for
setup, JSON/streaming checks, budget exhaustion, cancellation, outages, and
operator reconciliation. Budgeted teams require PostgreSQL; database failures
block admission, and unknown usage remains reserved. There is no alternate store.

```powershell
docker compose up -d postgres redis
# Set GATEWAY_DATABASE_URL in .env first (see the guide).
.\.venv\Scripts\python.exe -m llm_gateway.budgets migrate
.\.venv\Scripts\python.exe scripts/configure_budget.py --team demo --daily-tokens 2000
# Restart the gateway, then inspect without making an LLM call:
.\.venv\Scripts\python.exe scripts/check_budget.py
```

## Documentation and release scope

This revision covers the local-development gateway: authenticated Groq/OpenRouter
chat, streaming, Redis admission limits, PostgreSQL token budgets, generation
deadlines, circuit breakers, request IDs and metrics. A separate local staging
stack adds HTTPS, revocable credentials and private operator access. Follow the
[staging walkthrough](docs/staging.md) and [evaluation](docs/evaluations/staging.md).
The development Compose stack must not be exposed as a production service.

| Task | Guide |
| --- | --- |
| Understand request flow and provider selection | [Architecture](docs/architecture.md) |
| Test streaming, usage and cancellation | [Streaming](docs/streaming.md) |
| Test admission limits and concurrency | [Rate limits](docs/rate-limits.md) |
| Inspect reservations and reconcile unknown usage | [Budgets](docs/budgets.md) |
| Test deadlines, dependency failures and circuit recovery | [Resilience](docs/resilience.md) |
| Review validation requirements and remaining work | [Testing](docs/testing.md) and [roadmap](docs/roadmap.md) |

A successful HTTP status alone does not prove streaming success: inspect SSE error
events and final usage. A failed request does not prove zero provider consumption;
check its reservation before resending. The gateway never automatically retries
or switches providers.
