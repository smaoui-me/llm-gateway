# LLM Gateway

A foundation for a multi-provider LLM API gateway with per-team rate limits,
budgets, fallback routing, and unified observability. Python 3.11+ and FastAPI.

**Status: scaffold.** Health checks, environment settings, baseline Python/process
metrics, and API documentation run today. Chat proxying, authentication, Redis
enforcement, provider adapters, tracing, and dashboards are planned, not implemented.

## Local development (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e '.[dev]'
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m uvicorn llm_gateway.main:app --reload
```

Open http://localhost:8000/docs, http://localhost:8000/healthz, or
http://localhost:8000/metrics/. No provider credentials or Redis are needed yet.
On macOS/Linux use `.venv/bin/python` and `cp` instead.

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
```

## Local infrastructure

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
