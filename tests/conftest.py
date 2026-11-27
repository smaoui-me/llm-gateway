"""Real PostgreSQL fixtures use unique team names and delete only their own rows."""

import os
from uuid import uuid4

import psycopg
import pytest

from llm_gateway.budgets.migrations import migrate


@pytest.fixture(scope="session")
def database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests")
    migrate(url)  # An explicitly configured but unavailable database must fail.
    return url


@pytest.fixture
def budget_team(database_url):
    team = "test-budget-" + uuid4().hex
    yield team
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "DELETE FROM gateway_budget_audit WHERE reservation_id IN "
            "(SELECT id FROM gateway_budget_reservations WHERE team=%s)",
            (team,),
        )
        conn.execute("DELETE FROM gateway_budget_reservations WHERE team=%s", (team,))
        conn.execute("DELETE FROM gateway_budget_accounts WHERE team=%s", (team,))
