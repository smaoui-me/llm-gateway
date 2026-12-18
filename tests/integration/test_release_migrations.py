import psycopg
import pytest

from llm_gateway.budgets.migrations import migrate

pytestmark = pytest.mark.postgres


def test_changed_applied_migration_is_rejected(database_url):
    with psycopg.connect(database_url) as conn:
        original = conn.execute(
            "SELECT checksum FROM gateway_schema_migrations WHERE version=1"
        ).fetchone()[0]
        conn.execute("UPDATE gateway_schema_migrations SET checksum='changed' WHERE version=1")
    try:
        with pytest.raises(RuntimeError, match="checksum differs"):
            migrate(database_url)
        with psycopg.connect(database_url) as conn:
            assert conn.execute("SELECT count(*) FROM gateway_schema_migrations").fetchone()[0] == 2
            assert conn.execute("SELECT to_regclass('gateway_budget_reservations')").fetchone()[0]
    finally:
        with psycopg.connect(database_url) as conn:
            conn.execute(
                "UPDATE gateway_schema_migrations SET checksum=%s WHERE version=1", (original,)
            )
    migrate(database_url)
