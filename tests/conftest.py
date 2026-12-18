"""Real PostgreSQL fixtures use unique team names and delete only their own rows."""

import os
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from llm_gateway.budgets.migrations import migrate


@pytest.fixture(scope="session")
def database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests")
    # The configured database is only a provisioning connection. Never migrate
    # or run application tests against it; each session gets a disposable database.
    name = "gateway_test_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
    isolated_url = make_conninfo(url, dbname=name)
    try:
        migrate(isolated_url)  # An unavailable configured database must fail.
        yield isolated_url
    finally:
        with psycopg.connect(url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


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
