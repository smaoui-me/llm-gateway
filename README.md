# LLM Gateway

A foundation for a multi-provider LLM API gateway with per-team rate limits,
budgets, fallback routing, and unified observability. Python 3.11+ and FastAPI.

**Status: first Groq integration.** Non-streaming text chat, health checks,
environment settings, baseline Python/process metrics, and API docs work.
OpenRouter, team authentication, Redis enforcement, retries/fallback, streaming,
tracing, and dashboards are still planned. Run locally until authentication is added.

## Local development (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e '.[dev]'
# First setup only: preserve .env if you already configured credentials.
if (!(Test-Path .env)) { Copy-Item .env.example .env }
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

To use chat in Docker, pass `GROQ_API_KEY`, `GROQ_MODEL`, and `GROQ_BASE_URL`
to the gateway container via environment configuration. The default Compose
file does not inject your local `.env` into the container.

```powershell
docker compose up --build -d
docker compose down
```

Services: gateway on 8000, Redis on 6379, Prometheus on 9090, Grafana on 3000.
Grafana starts with its default local login `admin` / `admin` and prompts for a
password change. Prometheus is provisioned as its data source. Redis is available
for Phase 2 but the application does not connect to it yet. Ports bind to loopback;
this configuration is for local development. Grafana data persists in a volume.

## Structure

```text
src/llm_gateway/
  api/             HTTP endpoints
  core/            Settings and shared concerns
  schemas/         Unified request/response contracts
  providers/       Provider adapters
  policies/        Team permissions and enrichment
  routing/         Model tiers and fallback selection
  limits/          Rate limiting and budgets
  resilience/      Retries, health, and circuit breakers
  observability/   Traces, metrics, and logging
config/            Example policy design (not loaded yet)
infra/             Prometheus and Grafana configuration
tests/             Unit, integration, and load-test locations
docs/              Architecture and implementation roadmap
.github/workflows/ CI checks
```

Start with [the roadmap](docs/roadmap.md) and [architecture](docs/architecture.md).
Dependencies use bounded version ranges; introduce a lockfile before deployments.
Never commit `.env` files or provider/team keys. GitHub hosting and deployment
are not configured by this scaffold.

## Test the Groq chat endpoint

Set `GROQ_API_KEY` in `.env`; `GROQ_MODEL` selects the one allowed model and
`GROQ_BASE_URL` defaults to `https://api.groq.com/openai/v1`. Restart the server
after changing environment settings. `GATEWAY_PROVIDER_TIMEOUT_SECONDS` defaults
to 60 seconds per upstream HTTP operation. The shared HTTP client closes on shutdown.

With the server running, use a second PowerShell terminal:

```powershell
$body = @{
  messages = @(@{ role = 'user'; content = 'Reply with: API works' })
  max_completion_tokens = 256
} | ConvertTo-Json -Depth 5
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/chat/completions -ContentType 'application/json' -Body $body
```

The endpoint accepts text messages with `system`, `user`, or `assistant` roles,
optional `temperature` (0–2), and `max_completion_tokens` (1–8192, default 512).
Omit `model` to use the configured model; any different model is rejected.
`stream: true`, tools, images, and unknown fields return 422. This is a supported
subset of chat completions, not full API compatibility. Responses contain the
served model, choices, finish reason, and token usage. A token limit may be reached
before a reasoning model generates visible text; inspect `finish_reason`.

Errors use `{"error": {"code": "...", "message": "..."}}` for provider failures:
missing key → 503; upstream credentials rejected → 502; upstream rate limit → 429
(preserving Retry-After); timeout → 504; network/server/invalid response → 502;
rejected request/model → 400. Request schema errors use FastAPI's 422 format.
No automatic retries or fallback are implemented. Upstream error bodies and
credentials are never included in gateway error responses.

The automated suite uses simulated HTTP responses and consumes no API quota.
An explicit live smoke test sends one request through the ASGI endpoint to Groq:

```powershell
.\.venv\Scripts\python.exe scripts/smoke_groq.py
```

Provider contract: [Groq chat API reference](https://console.groq.com/docs/api-reference).
