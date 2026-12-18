# Release preparation and promotion

**Status: locally tested release candidate, not a production deployment.** The repository supplies a hardened single-host staging configuration. It does not provide high availability, a production host/domain, a deployed telemetry backend, or an automated production deployment pipeline.

```mermaid
flowchart LR
    Source[Reviewed source + uv.lock] --> Check[Locked installs, tests, audits]
    Check --> Image[Pinned base image + runtime hashes]
    Image --> Smoke[Non-root, read-only, health, shutdown]
    Smoke --> Stage[Private staging and proxy tests]
    Stage --> Gate{Operational evidence approved?}
    Gate -->|Yes| Promote[Promote the tested image digest]
    Gate -->|No| Block[Do not expose production traffic]
```

## What is implemented

| Area | Current behavior | Remaining release responsibility |
|---|---|---|
| Container | Python base pinned by digest; UID/GID 10001; application files owned by root; staging filesystem read-only; capabilities dropped | Scan OS packages and exercise target host/architecture |
| Dependencies | `uv.lock` resolves exact versions; runtime/CI exports contain hashes; Docker/CI enforce those hashes | Review upgrades, rerun tests, rebuild and promote deliberately |
| Configuration | Environment enum; protected auth/docs/operator settings; HTTPS provider URLs without userinfo/query; explicit missing secrets directory fails | Validate actual policies, endpoint/network access and selected provider credentials |
| Secrets | Excluded from build context/Git; file-mounted staging secrets; no credentials passed to teams | Host filesystem permissions, rotation, encrypted off-host storage; Compose secrets are not a vault |
| Migrations | Separate bootstrap/migrator/runtime/operator roles; advisory locking, transactions and migration checksum verification | Backup before upgrade; review schema compatibility and grants; serialize deployment operations |
| Health | `/healthz` is liveness; operator-protected `/readyz` checks configured keys and active local dependencies, never calls a provider | Configure load-balancer readiness privately; container health currently checks liveness only |
| Shutdown | SIGTERM to Python/Uvicorn PID 1; 30-second Uvicorn grace and 45-second Compose stop grace | Test target proxy drain and termination; hard kills cannot complete accounting cleanup |
| Logs | Container entry point emits JSON; safe fields, request/trace IDs, reservation IDs for accounting failures; raw library messages/exceptions omitted | Central collection, retention, access policy and alert ownership |
| Vulnerabilities | `pip-audit` checks runtime and CI locks; failures stop CI; scheduled weekly checks | OS/container scanning and policy for newly disclosed vulnerabilities |
| CI/CD | Tests on Python 3.11/3.12/3.14, real Redis/PG, dependency audits, image build/smoke; Actions pinned to SHAs | Branch protection/required checks; registry publishing/signing and deployment are **not** configured |
| Operations | Key rotation, isolated restore drill, budget reconciliation, manual staging checks documented | Full off-host recovery drill, SLOs, alert drills, capacity and proxy tests |

The release image includes tracing dependencies but tracing remains disabled by default. It does not include pytest, load tools or the audit CLI. Application source is loaded from `/app/src`; no unpinned build-backend resolution occurs in the image. Local editable development installs remain a convenience path, not release evidence.

## Verify the candidate locally

From the repository root, using a virtual environment:

```powershell
.\.venv\Scripts\python.exe -m pip install uv==0.14.0
.\.venv\Scripts\python.exe -m uv lock --check
.\.venv\Scripts\python.exe -m pip install --require-hashes -r requirements/ci.txt
$env:PYTHONPATH = (Join-Path $PWD 'src')
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
```

Start isolated PostgreSQL/Redis and set `TEST_DATABASE_URL` and `TEST_REDIS_URL` using the [load-testing instructions](load-testing.md). The PostgreSQL role needs CREATEDB: tests create/migrate/drop their own child database, never the provisioning database.

```powershell
.\.venv\Scripts\python.exe -m pytest -q
New-Item -ItemType Directory -Force artifacts | Out-Null
.\.venv\Scripts\python.exe -m pip_audit -r requirements/runtime.txt --no-deps --disable-pip --format json --output artifacts/runtime-audit.json
.\.venv\Scripts\python.exe -m pip_audit -r requirements/ci.txt --no-deps --disable-pip --format json --output artifacts/ci-audit.json
docker build --pull -t llm-gateway:release-check .
.\.venv\Scripts\python.exe scripts/check_release_image.py --image llm-gateway:release-check
```

The smoke checker publishes no ports, uses no real credentials and removes only its own uniquely named container. It verifies non-root execution, denied writes to `/app`, liveness, intentionally unavailable readiness, query redaction, JSON logs and normal SIGTERM exit. Stream cancellation/shutdown and uncertain usage are separately tested against a real ASGI server and isolated PostgreSQL.

An audit requires access to the advisory service. Failure to contact it is not a clean audit. A clean result means no *known reported* vulnerabilities in the audited Python dependencies at that time; it is not a security guarantee or an OS scan. CI stores audit JSON artifacts and has no blanket vulnerability ignore list.

## Update dependencies and images

Do not edit generated requirements files manually. Use the pinned lock tool:

```powershell
.\.venv\Scripts\python.exe -m uv lock --upgrade-package PACKAGE_NAME
.\.venv\Scripts\python.exe -m uv export --locked --no-emit-project --no-dev --extra tracing --output-file requirements/runtime.txt
.\.venv\Scripts\python.exe -m uv export --locked --no-emit-project --all-extras --output-file requirements/ci.txt
```

Review `pyproject.toml`, `uv.lock` and both exports together. CI regenerates exports and rejects drift. Dependabot proposes uv/Docker/Actions updates; a lock update also requires refreshed exports. Verify new base/service digests from their registries and update Dockerfile, staging Compose and CI service definitions consistently. Development Compose tags remain convenient, mutable local defaults. Digest pinning requires active maintenance; it does not apply security updates automatically.

## Stage, migrate, promote, roll back

1. Complete [staging preparation and checks](staging.md) with synthetic or explicitly authorized live requests. Do not merge staging Compose with development Compose. Do not log or attach rendered secret values.
2. Save an encrypted backup and verify restoration. Preserve role ownership/grants and secret files separately; a table-only restore is insufficient. Record the existing image digest, schema versions and policies.
3. Before an upgrade, drain new traffic and stop gateway workers before changing incompatible state protocols. The circuit generation-fencing upgrade requires a new shared namespace for all new workers; see [resilience](resilience.md). Old/new circuit protocols must not share state.
4. Run bootstrap explicitly for the candidate image and wait for success. Fresh installations use its admin role to establish roles; schema changes run as the migrator. Runtime credentials must not acquire DDL privileges. Never edit applied SQL migrations; append a reviewed migration and update the migration list.
5. Start the candidate, verify operator readiness, permissions, budgets, error behavior, SSE cancellation through the edge, and logs. Readiness does not prove provider authentication or availability; only an explicitly authorized provider call can do that.
6. Promote **the tested registry digest**, not a mutable tag or a newly rebuilt artifact. For an existing reviewed registry image use `docker compose ... up --no-build`; the concrete registry and publish process are not configured here. Do not use `up --build` for digest promotion.
7. If verification fails, stop new traffic. Roll back the image only if the prior version supports the current schema and state protocol. Do not automatically reverse migrations, delete volumes, or refund uncertain reservations. Use the reviewed restore/reconciliation plan where compatibility is absent.

Single-host Compose is adequate for local/staging validation; no concrete need for Kubernetes has been established. Before real production traffic, choose hosting and demonstrate TLS/network restrictions, dependency durability/availability, proxy drain behavior, encrypted off-host recovery, OS-image scan policy, bounded JSON-response handling, monitoring/alerts, and capacity on the actual topology. Remaining application limitations are recorded in the [provider review](provider-streaming-review.md).

References: [uv lock/sync behavior](https://docs.astral.sh/uv/concepts/projects/sync/), [pip-audit scope](https://github.com/pypa/pip-audit), and [Docker build/pinning guidance](https://docs.docker.com/build/building/best-practices/).
