# Circuit breaker reliability matrix

Tests use real Redis, isolated key namespaces and synthetic provider responses.
No provider credits are consumed. Existing budget changes are separate work.

| Scenario | Required result | Coverage |
| --- | --- | --- |
| Closed | Admit requests; success resets failures; neutral does not add failures | `test_closed_failure_threshold_success_reset_and_neutral_outcomes` |
| Open | Reject before dispatch; include Retry-After | Threshold test; `test_gateway_workers_share_circuit_and_never_switch_provider` |
| Half-open | One leased probe across workers | `test_distributed_recovery_allows_one_probe_and_fences_stale_results` |
| Successful recovery | Reset failure count and close | `test_actual_cooldown_and_half_open_outcome[success]` |
| Repeated failures | Open at threshold; failed probe reopens | Threshold test; cooldown outcome tests |
| Concurrent transitions | Old successes cannot undo opening; only one replacement probe | `test_concurrent_failures_open_once_and_ignore_old_completions`; released-probe test |
| Multiple gateways | Share state and selected-provider behavior | Existing two-application test; rejected-admission test |
| Redis unavailable | Explicit error in closed/open/half-open; no local substitute | `test_unavailable_redis_never_substitutes_local_state`; existing gateway outage/feedback tests |
| Provider recovery | One healthy probe re-enables subsequent calls | Existing gateway recovery test; cooldown outcome tests |
| Expiration | Cooldown uses Redis time; lease replacement fences old probe; old feedback cannot resurrect an expired key | Cooldown, abandoned-probe and expired-state tests |
| Local admission rejects probe | Next eligible caller can probe immediately, without declaring health | `test_rejected_admission_releases_recovery_probe_for_another_team` |
| Protocol upgrade | Old-format state fails closed without mutation | `test_legacy_state_requires_explicit_coordinated_upgrade` |

New tests live in `tests/integration/test_circuit_transitions.py`; existing coverage
is in `test_circuit.py`, `test_resilience.py` and `test_budget_api.py`.

## Strategy

A Lua script atomically changes one hash per provider/endpoint/model. Redis time
controls cooldown and lease timestamps. A random generation identifies each newly
created hash; epochs fence transitions within that generation; probe tokens
identify the single recovery owner. Missing state can be created only by admission.

Closed-state failure counts follow completion order. A circuit opening does not
cancel requests already in flight. Keys persist until explicitly removed or lost;
automatic TTL expiry is not a health-state transition. Lease duration remains the
generation deadline plus 30 seconds. Tests check that duration and accelerate only
the isolated lease timestamp to test replacement; cooldown tests use actual time.

Redis-outage cases use an unavailable Redis endpoint. They verify failure handling,
not Redis cluster failover or network partition recovery. No such availability
claim is made.

## Test-first findings

Final validation: the expanded 16-case transition matrix passes as part of the full **292-passing-test** regression run with real isolated Redis and PostgreSQL. Lint and formatting checks pass. See [the combined evaluation](provider-tracing-load.md) for environment and limitations.

Before implementation changes, the new matrix produced **5 failures and 9 passes**:
four expired-key cases allowed stale feedback to recreate/change state, and local
admission rejection delayed recovery on another gateway instance. The fixes add
generation fencing and a separate `not_dispatched` probe outcome. The versioned
state protocol requires the coordinated upgrade documented in `../resilience.md`.

Run with a dedicated Redis service and `TEST_REDIS_URL` configured:

```powershell
python -m pytest -q tests/integration/test_circuit_transitions.py tests/integration/test_circuit.py tests/integration/test_resilience.py tests/unit/test_resilience_settings.py
```
