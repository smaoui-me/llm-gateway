# Local staging evaluation — 2026-12-17

Validated on Windows with Docker Desktop, Python 3.14 on the host and Python 3.12
in the gateway image, real PostgreSQL 17, Redis 7 and Caddy 2. No AWS resources or
live provider requests were used for this evaluation.

| Check | Observed result |
|---|---|
| Full regression suite with real PostgreSQL/Redis | 214 passed |
| Ruff lint and formatting | Passed |
| Bootstrap on a fresh staging volume | Successful migrations and role grants |
| Bootstrap run again | Successful; existing credential preserved |
| HTTPS using exported local CA | Verified certificate; no insecure override |
| Public diagnostics/docs paths | 404 |
| Missing/invalid team key | 401 |
| Active team key budget read | 200 |
| Issue replacement then revoke original | Original 401, replacement 200 without restart |
| Private readiness and metrics | 401 unauthenticated, 200 with operator token |
| Runtime SQL privilege inspection | Cannot issue/revoke/delete keys, change audit, or create tables |
| Backup restored into disposable database | Six tables readable; two migrations, one key and its audit event restored |

The backup drill ran before the rotation test, so its snapshot contains the
original issued key. It does not establish an off-host recovery SLA. The restore
database was removed; the archive remains in ignored `backups/`.

Integration tests additionally prove cross-team reservation denial, two-instance
authentication, expiry, concurrent idempotent revocation, explicit 503 on
authentication database failure, secret output exclusion, and rejection of
insecure staging configuration.

One existing dependency deprecation warning remains: FastAPI's test client reports
its httpx integration as deprecated in favor of httpx2. Tests pass; dependency
pinning and an evaluated upgrade belong in the next release-hardening step.

Not yet measured: proxy-level streaming disconnect timing, sustained network load,
multi-host failover, encrypted off-host disaster recovery, AWS provisioning and
AWS-specific datastore TLS/IAM integration. No production capacity or availability
claim is made. Follow [the manual staging walkthrough](../staging.md) to reproduce
the checks; use `--send` only for an explicit provider smoke test.
