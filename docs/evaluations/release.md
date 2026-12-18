# Local release verification — 2026-12-18

This verifies the current working-tree release preparation, not a published release or a production deployment.

| Check | Actual result |
|---|---|
| Host regression, Python 3.14, locked dependencies, isolated PG/Redis | 306 passed, zero skips, 1 TestClient deprecation warning, 46.77 seconds |
| Ruff | Lint passed; 106 files passed formatting |
| uv lock and regenerated exports | Valid; runtime/CI exports byte-identical |
| Runtime Python audit | 37 packages, zero reported vulnerabilities |
| CI Python audit | 66 packages, zero reported vulnerabilities |
| Final Python 3.12 Linux image build | Successful with hashed runtime dependencies and pinned base |
| Image smoke | UID 10001; read-only filesystem; health 200; unconfigured readiness 503; SIGTERM exit 0; 11 parseable JSON log entries; query absent |
| Staging Compose | `config --quiet` passed; existing staging stack not changed |
| Isolation cleanup | Zero remaining child test databases; provisioning database has zero public tables |

Final local image ID: `sha256:cd79d9d1b48e517b9b7ff56fc17b23d0e3d7965a631aeb3a7f180153abf2486f`. This is a local image ID, **not a registry manifest digest for deployment**.

New checks cover invalid environment names, unsafe protected provider URLs, hidden configuration inputs, missing explicit secrets directories, log field filtering, accounting correlation, and rejection of changed migration checksums. Existing real-server cancellation/shutdown tests also passed with the newly locked dependencies.

The GitHub workflow was updated but not executed remotely. The full suite ran on Windows/Python 3.14; the Linux/Python 3.12 image had a smoke check, not the full suite. No real provider requests, production deployment, OS-package vulnerability scan, proxy load/drain test, or off-host disaster-recovery drill was performed.

Independent review after these checks reproduced JSON `finish_reason: "error"` being classified as success, unlike SSE. It also identified a shutdown-budget risk: 30 seconds of server grace plus explicit cleanup allowances (5 + 10 + 2 seconds) can exceed Compose's 45-second stop grace, before lifespan/exporter cleanup. These remain release risks; ordinary successful smoke/shutdown tests do not disprove them.

See the [release runbook](../release.md) and [provider limitations](../provider-streaming-review.md). No changes were committed, pushed or deployed during this release-preparation step.
