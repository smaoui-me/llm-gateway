"""Real PostgreSQL atomicity, admission, and ambiguous-commit regression tests."""

import asyncio
from contextlib import contextmanager
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from llm_gateway.budgets.store import BudgetStore
from llm_gateway.providers.base import ProviderError

pytestmark = pytest.mark.postgres


def test_conflicting_concurrent_settlements_commit_exactly_one_total(database_url, budget_team):
    async def run():
        stores = [BudgetStore(database_url) for _ in range(2)]
        for store in stores:
            await store.open()
        try:
            row = await stores[0].reserve(budget_team, 100, 80, "groq", "model")
            await stores[0].dispatch(row["id"])
            await stores[0].uncertain(row["id"], "usage_unconfirmed")
            results = await asyncio.gather(
                stores[0].settle(row["id"], 25),
                stores[1].settle(row["id"], 30),
                return_exceptions=True,
            )
            successful = [result for result in results if isinstance(result, dict)]
            failures = [result for result in results if isinstance(result, ProviderError)]
            assert len(successful) == len(failures) == 1
            assert failures[0].code == "settlement_conflict"
            actual = successful[0]["actual_tokens"]
            summary = await stores[0].summary(budget_team, 100)
            assert summary["consumed_tokens"] == actual
            assert summary["reserved_tokens"] == 0
            assert summary["available_tokens"] == 100 - actual
            with psycopg.connect(database_url) as conn:
                assert (
                    conn.execute(
                        "SELECT count(*) FROM gateway_budget_audit WHERE reservation_id=%s",
                        (row["id"],),
                    ).fetchone()[0]
                    == 1
                )
        finally:
            for store in stores:
                await store.close()

    asyncio.run(run())


@contextmanager
def reject_write(url, table, event, column, value):
    """Fail inside PostgreSQL after a targeted write, including earlier transaction writes."""
    name = "test_reject_" + uuid4().hex
    with psycopg.connect(url) as conn:
        conn.execute(
            sql.SQL(
                "CREATE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql AS $$ "
                "BEGIN RAISE EXCEPTION 'injected ledger failure'; END $$"
            ).format(sql.Identifier(name))
        )
        conn.execute(
            sql.SQL(
                "CREATE TRIGGER {} AFTER {} ON {} FOR EACH ROW "
                "WHEN (NEW.{} = {}) EXECUTE FUNCTION {}()"
            ).format(
                sql.Identifier(name),
                sql.SQL(event),
                sql.Identifier(table),
                sql.Identifier(column),
                sql.Literal(value),
                sql.Identifier(name),
            )
        )
    try:
        yield
    finally:
        with psycopg.connect(url) as conn:
            conn.execute(
                sql.SQL("DROP TRIGGER {} ON {}").format(sql.Identifier(name), sql.Identifier(table))
            )
            conn.execute(sql.SQL("DROP FUNCTION {}()").format(sql.Identifier(name)))


@pytest.mark.parametrize("operation", ["reserve", "dispatch", "settle", "uncertain"])
def test_database_failure_rolls_back_entire_ledger_operation(database_url, budget_team, operation):
    async def run():
        store = BudgetStore(database_url)
        await store.open()
        rid = uuid4()
        try:
            # Seed an existing account so reservation rollback is observable.
            await store.reserve(budget_team, 100, 10, "groq", "model")
            if operation != "reserve":
                await store.reserve(budget_team, 100, 60, "groq", "model", rid)
            if operation in {"settle", "uncertain"}:
                await store.dispatch(rid)
            before = await store.summary(budget_team, 100)

            async def act():
                if operation == "reserve":
                    return await store.reserve(budget_team, 100, 60, "groq", "model", rid)
                if operation == "settle":
                    return await store.settle(rid, 25)
                if operation == "uncertain":
                    return await store.uncertain(rid, "provider_failed")
                return await store.dispatch(rid)

            table = (
                "gateway_budget_audit" if operation == "settle" else "gateway_budget_reservations"
            )
            column = "reservation_id" if operation == "settle" else "id"
            event = "INSERT" if operation in {"reserve", "settle"} else "UPDATE"
            with reject_write(database_url, table, event, column, rid):
                with pytest.raises(ProviderError) as error:
                    await act()
                assert error.value.code == "budget_store_unavailable"
            assert await store.summary(budget_team, 100) == before
            with psycopg.connect(database_url) as conn:
                assert (
                    conn.execute(
                        "SELECT count(*) FROM gateway_budget_audit WHERE reservation_id=%s", (rid,)
                    ).fetchone()[0]
                    == 0
                )
            if operation == "reserve":
                with pytest.raises(ProviderError) as missing:
                    await store.reservation(budget_team, rid)
                assert missing.value.code == "reservation_not_found"
            else:
                row = await store.reservation(budget_team, rid)
                assert row["state"] == ("reserved" if operation == "dispatch" else "dispatched")
                assert row["actual_tokens"] is None
            # A failed transaction must not poison the pooled connection.
            await act()
            after = await store.summary(budget_team, 100)
            assert after["reserved_tokens"] == (10 if operation == "settle" else 70)
            assert after["consumed_tokens"] == (25 if operation == "settle" else 0)
        finally:
            await store.close()

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["reserve", "settle"])
def test_lost_commit_acknowledgement_does_not_double_charge(
    database_url, budget_team, monkeypatch, operation
):
    async def run():
        store = BudgetStore(database_url)
        await store.open()
        rid = uuid4()
        try:
            if operation == "settle":
                await store.reserve(budget_team, 100, 60, "groq", "model", rid)
                await store.dispatch(rid)
            transaction = store._transaction

            @contextmanager
            def committed_but_ack_lost():
                with transaction() as conn:
                    yield conn
                raise psycopg.OperationalError("Injected lost commit acknowledgement")

            async def act():
                if operation == "reserve":
                    return await store.reserve(budget_team, 100, 60, "groq", "model", rid)
                return await store.settle(rid, 25)

            with monkeypatch.context() as patch:
                patch.setattr(store, "_transaction", committed_but_ack_lost)
                with pytest.raises(ProviderError) as error:
                    await act()
                assert error.value.code == "budget_store_unavailable"
                if operation == "reserve":
                    assert error.value.headers["X-Budget-Reservation-ID"] == str(rid)
            # Explicit inspection/repetition in this test, never an automatic gateway retry.
            await act()
            if operation == "settle":
                await store.uncertain(rid, "late_cleanup")
                assert (await store.reservation(budget_team, rid))["state"] == "settled"
            summary = await store.summary(budget_team, 100)
            assert summary["reserved_tokens"] == (60 if operation == "reserve" else 0)
            assert summary["consumed_tokens"] == (0 if operation == "reserve" else 25)
            with psycopg.connect(database_url) as conn:
                assert conn.execute(
                    "SELECT count(*) FROM gateway_budget_audit WHERE reservation_id=%s", (rid,)
                ).fetchone()[0] == (0 if operation == "reserve" else 1)
        finally:
            await store.close()

    asyncio.run(run())


def test_concurrent_settlement_and_admission_with_nondefault_database_isolation(
    database_url, budget_team
):
    async def run():
        url = make_conninfo(database_url, options="-c default_transaction_isolation=serializable")
        stores = [BudgetStore(url, timeout=15) for _ in range(2)]
        for store in stores:
            await store.open()
        try:

            def isolation():
                with stores[0]._transaction() as conn:
                    return conn.execute("SHOW transaction_isolation").fetchone()[
                        "transaction_isolation"
                    ]

            assert await stores[0]._run(isolation) == "read committed"
            initial = await stores[0].reserve(budget_team, 100, 100, "groq", "model")
            await stores[0].dispatch(initial["id"])

            async def reserve(i):
                try:
                    return await stores[i % 2].reserve(budget_team, 100, 10, "groq", "model")
                except ProviderError as exc:
                    assert exc.code == "team_budget_exhausted"
                    return None

            results = await asyncio.gather(
                *(stores[i % 2].settle(initial["id"], 30) for i in range(10)),
                *(reserve(i) for i in range(30)),
            )
            admitted = sum(row is not None for row in results[10:])
            summary = await stores[0].summary(budget_team, 100)
            assert summary["consumed_tokens"] == 30
            assert summary["reserved_tokens"] == admitted * 10
            assert summary["consumed_tokens"] + summary["reserved_tokens"] <= 100
            # Fill exactly the remaining capacity and prove the next request is rejected.
            for i in range(7 - admitted):
                assert await reserve(i) is not None
            assert await reserve(0) is None
            with psycopg.connect(database_url) as conn:
                assert (
                    conn.execute(
                        "SELECT count(*) FROM gateway_budget_audit WHERE reservation_id=%s",
                        (initial["id"],),
                    ).fetchone()[0]
                    == 1
                )
        finally:
            for store in stores:
                await store.close()

    asyncio.run(run())
