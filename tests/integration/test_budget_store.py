import asyncio
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import psycopg
import pytest

from llm_gateway.budgets.migrations import migrate
from llm_gateway.budgets.store import BudgetStore
from llm_gateway.providers.base import ProviderError

pytestmark = pytest.mark.postgres


@asynccontextmanager
async def opened(url):
    store = BudgetStore(url, timeout=15)
    await store.open()
    try:
        yield store
    finally:
        await store.close()


def test_migration_can_be_repeated_without_changing_data(database_url, budget_team):
    async def run():
        async with opened(database_url) as store:
            row = await store.reserve(budget_team, 100, 40, "groq", "model")
            migrate(database_url)
            assert (await store.reservation(budget_team, row["id"]))["estimated_tokens"] == 40

    asyncio.run(run())


def test_two_pools_cannot_oversubscribe_daily_budget(database_url, budget_team):
    async def run():
        async with opened(database_url) as first, opened(database_url) as second:

            async def reserve(index):
                try:
                    return await (first if index % 2 else second).reserve(
                        budget_team, 1000, 100, "groq", "model"
                    )
                except ProviderError as exc:
                    assert exc.code == "team_budget_exhausted"
                    return None

            results = await asyncio.gather(*(reserve(i) for i in range(200)))
            assert sum(r is not None for r in results) == 10
            summary = await first.summary(budget_team, 1000)
            assert summary["reserved_tokens"] == 1000
            assert summary["consumed_tokens"] == summary["available_tokens"] == 0

    asyncio.run(run())


def test_reservation_and_settlement_are_idempotent_and_conflicts_rejected(
    database_url, budget_team
):
    async def run():
        async with opened(database_url) as store:
            rid = uuid4()
            await asyncio.gather(
                *(store.reserve(budget_team, 1000, 100, "groq", "model", rid) for _ in range(20))
            )
            assert (await store.summary(budget_team, 1000))["reserved_tokens"] == 100
            await store.dispatch(rid)
            with pytest.raises(ProviderError, match="another attempt"):
                await store.dispatch(rid)
            await asyncio.gather(*(store.settle(rid, 30) for _ in range(20)))
            summary = await store.summary(budget_team, 1000)
            assert (
                summary["consumed_tokens"],
                summary["reserved_tokens"],
                summary["available_tokens"],
            ) == (30, 0, 970)
            with pytest.raises(ProviderError) as error:
                await store.settle(rid, 29)
            assert error.value.code == "settlement_conflict"
            await store.uncertain(rid, "late_cleanup")
            assert (await store.reservation(budget_team, rid))["state"] == "settled"
            with psycopg.connect(database_url) as conn:
                assert (
                    conn.execute(
                        "SELECT count(*) FROM gateway_budget_audit WHERE reservation_id=%s", (rid,)
                    ).fetchone()[0]
                    == 1
                )

    asyncio.run(run())


def test_usage_above_estimate_is_recorded_and_blocks_new_admission(database_url, budget_team):
    async def run():
        async with opened(database_url) as store:
            row = await store.reserve(budget_team, 100, 50, "groq", "model")
            await store.dispatch(row["id"])
            await store.settle(row["id"], 120)
            summary = await store.summary(budget_team, 100)
            assert summary["consumed_tokens"] == 120
            assert summary["over_budget_tokens"] == 20
            with pytest.raises(ProviderError) as error:
                await store.reserve(budget_team, 100, 1, "groq", "model")
            assert error.value.code == "team_budget_exhausted"

    asyncio.run(run())


def test_uncertain_usage_survives_pool_restart_and_requires_operator_evidence(
    database_url, budget_team
):
    async def run():
        async with opened(database_url) as store:
            row = await store.reserve(budget_team, 100, 100, "groq", "model")
            rid = row["id"]
            await store.dispatch(rid)
            with pytest.raises(ProviderError) as error:
                await store.settle(rid, 0, actor="operator", evidence="Unverified")
            assert error.value.code == "reservation_active"
        async with opened(database_url) as store:
            assert (await store.summary(budget_team, 100))["available_tokens"] == 0
            await store.recover(rid, "operator", "Worker terminated; incident test-1")
            assert (await store.summary(budget_team, 100))["reserved_tokens"] == 100
            with pytest.raises(ValueError):
                await store.settle(rid, 30, actor="operator", evidence="")
            with pytest.raises(ValueError):
                await store.settle(rid, 30, actor="", evidence="Provider record")
            await store.settle(rid, 30, actor="operator", evidence="Provider usage export test-1")
            assert (await store.summary(budget_team, 100))["available_tokens"] == 70

    asyncio.run(run())


def test_policy_changes_fail_closed_and_reservations_are_team_scoped(database_url, budget_team):
    async def run():
        async with opened(database_url) as store:
            row = await store.reserve(budget_team, 100, 40, "groq", "model")
            with pytest.raises(ProviderError) as error:
                await store.reserve(budget_team, 200, 40, "groq", "model")
            assert error.value.code == "budget_policy_conflict"
            with pytest.raises(ProviderError) as error:
                await store.reservation("different-team", row["id"])
            assert error.value.status == 404
            assert (await store.summary(budget_team, 100))["reserved_tokens"] == 40

    asyncio.run(run())


def test_late_settlement_charges_original_utc_day(database_url, budget_team):
    async def run():
        rid = uuid4()
        with psycopg.connect(database_url) as conn:
            day = conn.execute(
                "SELECT (clock_timestamp() AT TIME ZONE 'UTC')::date - 1"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO gateway_budget_accounts"
                "(team, period_start, token_limit, reserved_tokens) VALUES (%s,%s,100,50)",
                (budget_team, day),
            )
            conn.execute(
                "INSERT INTO gateway_budget_reservations"
                "(id,team,period_start,estimated_tokens,provider,model,state) "
                "VALUES (%s,%s,%s,50,'groq','model','dispatched')",
                (rid, budget_team, day),
            )
        async with opened(database_url) as store:
            await store.reserve(budget_team, 100, 20, "groq", "model")
            await store.settle(rid, 30)
            today = await store.summary(budget_team, 100)
            assert today["reserved_tokens"] == 20 and today["consumed_tokens"] == 0
        with psycopg.connect(database_url) as conn:
            assert conn.execute(
                "SELECT reserved_tokens, consumed_tokens FROM gateway_budget_accounts "
                "WHERE team=%s AND period_start=%s",
                (budget_team, day),
            ).fetchone() == (0, 30)

    asyncio.run(run())


def test_reservation_survives_abrupt_worker_process_exit(database_url, budget_team):
    code = """
import asyncio, os
from llm_gateway.budgets.store import BudgetStore
async def run():
    store = BudgetStore(os.environ['TEST_DATABASE_URL'])
    await store.open()
    row = await store.reserve(os.environ['BUDGET_TEST_TEAM'], 100, 100, 'groq', 'model')
    await store.dispatch(row['id'])
    print(row['id'], flush=True)
    os._exit(17)  # Simulate process death: no cleanup or refund code can run.
asyncio.run(run())
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=20,
        env=dict(os.environ, TEST_DATABASE_URL=database_url, BUDGET_TEST_TEAM=budget_team),
    )
    assert result.returncode == 17
    rid = UUID(result.stdout.strip())

    async def run():
        async with opened(database_url) as store:
            assert (await store.reservation(budget_team, rid))["state"] == "dispatched"
            assert [row["id"] for row in await store.pending(budget_team)] == [rid]
            assert (await store.summary(budget_team, 100))["available_tokens"] == 0
            with pytest.raises(ProviderError) as error:
                await store.reserve(budget_team, 100, 1, "groq", "model")
            assert error.value.code == "team_budget_exhausted"
            await store.recover(rid, "test-operator", "Child worker exited with code 17")
            await store.settle(rid, 35, actor="test-operator", evidence="Confirmed usage record")
            assert (await store.summary(budget_team, 100))["available_tokens"] == 65
            assert await store.pending(budget_team) == []

    asyncio.run(run())
