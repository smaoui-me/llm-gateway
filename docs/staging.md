# Private staging and team access

The gateway runs as a service. Teams receive an HTTPS URL and their own key; they
do not need the repository, image, provider credentials, or database access.
People who administer the host or can pull the image can inspect its Python code.
Private repository/image permissions are the boundary; obfuscation is not.

```mermaid
flowchart LR
    Team[Team application and team key] -->|HTTPS 8443 locally| Edge[Caddy]
    Edge -->|Only approved API paths| API[Gateway]
    API -->|Read key hashes and update budgets| PG[(Private PostgreSQL)]
    API --> Redis[(Private Redis)]
    API -->|One explicit provider per request| Providers[Groq or OpenRouter]
    Operator[Trusted operator with Docker access] --> CLI[Key management CLI]
    CLI -->|Issue and revoke with audit records| PG
    Operator -->|Separate operator token| Diagnostics[Private readiness and metrics]
```

## 1. Prepare and start

Run these PowerShell commands from the repository root, with Docker Desktop
running. Keep the development stack separate: **do not merge** the staging file
with `compose.yaml`, which publishes database ports.

For a new installation only:

```powershell
.\.venv\Scripts\python.exe scripts/prepare_staging.py --teams staging-a staging-b
```

This copies provider keys from `.env` into ignored `.secrets/staging`, generates
separate database credentials, and configures a 2,000-token daily budget per team.
It does not modify `.env` and refuses to overwrite an existing staging directory.
Use `--providers groq` if only Groq is configured. Protect this directory with
your OS account permissions; Compose secrets are local files, not a vault.
Never share it with teams. On Linux run preparation as the account that runs
Compose, so the operator container UID can write credential exports.

After preparation, start the local staging stack:

```powershell
$compose = @('compose', '--env-file', '.secrets/staging/compose.env', '-f', 'compose.staging.yaml')
docker @compose config --quiet
docker @compose up --build -d
docker @compose ps
docker @compose logs bootstrap
```

Expected: PostgreSQL, Redis and gateway healthy; edge running; bootstrap exits
successfully. Only loopback ports 8080 and 8443 are published. The gateway runs
without root privileges and with a read-only root filesystem. The bootstrap
creates the schema explicitly and grants different permissions to the migrator,
runtime and operator database roles. It does not reset existing data or silently
change existing passwords.

## 2. Verify HTTPS and the public boundary

Caddy issues a local certificate for `localhost`. Export its **public** root
certificate and trust it only for the test client:

```powershell
New-Item -ItemType Directory -Force artifacts | Out-Null
docker @compose cp edge:/data/caddy/pki/authorities/local/root.crt artifacts/staging-root.crt
```

Use `https://localhost:8443` directly. The default HTTP redirect targets standard
HTTPS port 443, so the local 8080 redirect is not the correct testing URL. Do not
disable certificate checks with `-k` or `verify=False`.

Issue a credential on a new installation:

```powershell
docker @compose run --rm operator issue --team staging-a --label first-client --days 30 --actor smaou --reason 'Local validation' --output /exports/staging-a.json
```

The secret is written to `.secrets/staging/exports/staging-a.json`, never printed.
The file is created exclusively: pick a new filename if it already exists.
Use the credential file created by the issuance command:

```powershell
.\.venv\Scripts\python.exe scripts/check_staging.py --ca-file artifacts/staging-root.crt --key-file .secrets/staging/exports/staging-a.json
```

Expected: `/docs`, `/openapi.json`, `/healthz`, `/readyz`, `/metrics/` return
**404** through the edge; missing/invalid keys return **401**; the valid key can
read its budget with **200**. These checks spend no provider tokens.

An optional real provider request is explicit and uses your quota:

```powershell
.\.venv\Scripts\python.exe scripts/check_staging.py --ca-file artifacts/staging-root.crt --key-file .secrets/staging/exports/staging-a.json --send --provider groq
```

Expected: chat HTTP 200. If the provider or a dependency fails, the command fails
and prints the request ID where available. It does not retry or switch providers.
Repeat with `--provider openrouter` only if you want to test that provider too.

## 3. Edge case: revoke a key without restarting

```mermaid
sequenceDiagram
    participant O as Operator
    participant DB as Credential database
    participant T as Team client
    participant G as Gateway
    O->>DB: Issue replacement key and audit event
    T->>G: Validate replacement key
    G-->>T: 200
    O->>DB: Revoke old key and record reason
    T->>G: Next request with old key
    G->>DB: Check current revocation and expiry
    G-->>T: 401
```

Issue the replacement before revoking the old key. Use a fresh
filename such as `staging-a-rotated.json`:

```powershell
docker @compose run --rm operator issue --team staging-a --label rotated-client --days 30 --actor smaou --reason 'Practice rotation' --output /exports/staging-a-rotated.json
.\.venv\Scripts\python.exe scripts/check_staging.py --ca-file artifacts/staging-root.crt --key-file .secrets/staging/exports/staging-a-rotated.json
$old = Get-Content .secrets/staging/exports/staging-a.json -Raw | ConvertFrom-Json
docker @compose run --rm operator revoke --id $old.id --actor smaou --reason 'Replacement validated'
.\.venv\Scripts\python.exe scripts/check_staging.py --ca-file artifacts/staging-root.crt --key-file .secrets/staging/exports/staging-a.json --expected-status 401
.\.venv\Scripts\python.exe scripts/check_staging.py --ca-file artifacts/staging-root.crt --key-file .secrets/staging/exports/staging-a-rotated.json
docker @compose run --rm operator list --team staging-a
```

Expected: old key 401, new key 200, no restart. Repeating the revoke is safe and
does not create duplicate audit events. Expiry and revocation are checked on
every new request; they do not cancel already-running requests. A database outage
returns 503 instead of accepting a cached/static key. The audit actor is supplied
by a trusted operator; it is not verified against an external identity provider.

## 4. Verify the operator boundary

```powershell
.\.venv\Scripts\python.exe scripts/check_staging_operator.py
```

This uses your local Docker access, passes the operator token over stdin, and
checks private `/readyz` and `/metrics/`: 401 without the token, 200 with it.
It also verifies the runtime database user can read keys but cannot issue,
revoke, delete keys, change audit entries, or create tables. Team keys never
grant operator access. Docker/host administrators remain trusted.

## 5. Backup and restore drill

```powershell
.\.venv\Scripts\python.exe scripts/backup_staging.py --verify-restore
```

Creates a binary `pg_dump` archive under ignored `backups/`, restores it into a
new uniquely named database, queries all six restored tables, then drops only
that disposable database. The original database stays untouched. Keep the dump
private: it contains key hashes and team accounting/audit records. This checks
archive restoration, not a complete host-disaster recovery or recovery-time SLA.

The archive excludes ownership/ACLs. A real recovery needs the database roles,
correct migration ownership and runtime grants restored separately, followed by
readiness/auth/budget checks. Preserve the secrets and Caddy data separately in
an encrypted backup system. Do not use `docker compose down -v` as a restart.

## 6. Run regression tests

With the development PostgreSQL and Redis available on loopback:

```powershell
$env:TEST_DATABASE_URL = 'postgresql://gateway:gateway-local@127.0.0.1:5432/gateway_test'
$env:TEST_REDIS_URL = 'redis://127.0.0.1:6379/0'
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
```

The provisioning database must exist and its role needs CREATEDB. Tests create and
drop a disposable child database, use isolated team IDs, and cover
cross-team reservation access, expiry, concurrent revocation, two application
instances, unavailable authentication storage, and configuration rejection.

## Operational limits and next gate

This is single-host staging, not high availability. Redis restart can reset
admission/circuit state; PostgreSQL budgets and credentials persist in their
volume. Policies are configuration, so changes require a deliberate deployment.
Database role grants assume a fresh dedicated database, not an arbitrary existing
deployment with additional privileges. The Python base and staging dependency
images are pinned by digest. Runtime dependencies install from a hash-locked export.
The gateway image must still be promoted by its tested registry digest.

The next gate is a network load/disconnect evaluation through the proxy, an OS-image
vulnerability scan, an encrypted off-host recovery drill and hosting-specific validation.
See the [release runbook](release.md) for implemented checks and remaining gates. SSE is forwarded by Caddy without forced flushing
that would disable upstream cancellation. See [Caddy's streaming behavior](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy).
Hosting remains undecided. These scripts create no cloud resources.

## Release behavior

The container entry point emits JSON logs, disables raw access logs/proxy-header trust,
and allows 30 seconds for graceful shutdown; Compose allows 45 seconds before a kill.
Gateway/bootstrap logs rotate at 10 MB with three files in this staging configuration.
`/healthz` proves liveness only; authenticated `/readyz` must be checked privately before
promotion. Missing teams/keys or unavailable required dependencies return 503 readiness.
The supported environment names are `development`, `test`, `staging`, and `production`;
unknown names fail startup. Protected environments require HTTPS provider URLs without
embedded credentials or query parameters. Nothing here automatically publishes or deploys a release.
