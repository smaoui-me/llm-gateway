# Integration tests

Phase 5: concurrent Redis limit enforcement, budget reservation/settlement,
provider failure injection, circuit recovery, and streaming integrity.
Use mock providers; CI must not call paid APIs.

PostgreSQL tests use `TEST_DATABASE_URL` only to provision a uniquely named
`gateway_test_<uuid>` database for each pytest session. The configured test role
needs `CREATEDB`; the fixture migrates only the new database and drops it after
closing the stores. Do not point this setting at production. Redis tests use
unique namespaces in the instance selected by `TEST_REDIS_URL`.

Run budget checks with both services available:

```powershell
python -m pytest -q tests/integration/test_budget_store.py tests/integration/test_budget_transactions.py tests/integration/test_budget_api.py tests/unit/test_budget_policy.py tests/unit/test_budget_client.py
```

Transaction tests inject PostgreSQL trigger failures after writes to prove full
rollback. Lost-acknowledgement tests commit real transactions, then inject a
connection error at the caller boundary. They verify explicit inspection and
idempotent repetition; the gateway does not automatically retry.

Reservations enforce estimated admission under an account lock at explicit
`READ COMMITTED` isolation. Confirmed provider usage above its reservation remains
fully recorded, even if it causes an overage. Unknown usage stays reserved.
