"""PostgreSQL ledger with short transactions and consistent account-first locking.

Bounded worker threads keep blocking database I/O off the ASGI loop on Windows
and Linux alike. There is no retry of accounting operations or alternate store.
"""

import logging
from contextlib import contextmanager
from functools import partial
from uuid import UUID, uuid4

import anyio
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from llm_gateway.providers.base import ProviderError

logger = logging.getLogger(__name__)


class BudgetStore:
    def __init__(self, url: str, *, pool_size: int = 8, timeout: float = 5):
        self.pool = ConnectionPool(
            url,
            open=False,
            min_size=0,
            max_size=pool_size,
            timeout=timeout,
            kwargs={"autocommit": True, "row_factory": dict_row, "connect_timeout": 5},
        )
        self.slots = anyio.CapacityLimiter(pool_size)
        self.timeout = timeout

    async def open(self):
        self.pool.open()

    async def close(self):
        await anyio.to_thread.run_sync(self.pool.close)

    async def ready(self):
        def check():
            with self._transaction() as conn:
                # Check connectivity, schema presence and runtime read access without mutation.
                conn.execute("SELECT id FROM gateway_budget_reservations LIMIT 0")
                conn.execute("SELECT team FROM gateway_budget_accounts LIMIT 0")
                conn.execute("SELECT reservation_id FROM gateway_budget_audit LIMIT 0")

        await self._run(check)

    async def _run(self, operation, *args):
        try:
            # Do not abandon an in-flight transaction when its caller is cancelled.
            with anyio.fail_after(self.timeout):
                return await anyio.to_thread.run_sync(
                    partial(operation, *args), limiter=self.slots, abandon_on_cancel=False
                )
        except (psycopg.Error, PoolTimeout, TimeoutError) as exc:
            logger.error("budget_store_unavailable error_type=%s", type(exc).__name__)
            raise ProviderError(
                503, "budget_store_unavailable", "Budget accounting is temporarily unavailable."
            ) from exc

    @contextmanager
    def _transaction(self):
        with self.pool.connection() as conn, conn.transaction():
            conn.execute("SET LOCAL lock_timeout = '2s'")
            conn.execute("SET LOCAL statement_timeout = '5s'")
            yield conn

    @staticmethod
    def _today(conn):
        return conn.execute(
            "SELECT (clock_timestamp() AT TIME ZONE 'UTC')::date AS day"
        ).fetchone()["day"]

    @staticmethod
    def _policy(account, limit):
        if account["token_limit"] != limit:
            raise ProviderError(
                503, "budget_policy_conflict", "Active daily budget differs from configuration."
            )

    async def reserve(
        self,
        team: str,
        limit: int,
        estimate: int,
        provider: str,
        model: str,
        reservation_id: UUID | None = None,
    ):
        if type(estimate) is not int or estimate <= 0:
            raise ValueError("Reservation must contain a positive integer token estimate.")
        reservation_id = reservation_id or uuid4()
        try:
            return await self._run(
                self._reserve, team, limit, estimate, provider, model, reservation_id
            )
        except ProviderError as exc:
            if exc.code == "budget_store_unavailable":
                # A commit acknowledgement can be lost. Preserve the identifier
                # so operators can inspect a possibly committed reservation.
                exc.headers["X-Budget-Reservation-ID"] = str(reservation_id)
                logger.error("budget_reservation_unresolved reservation_id=%s", reservation_id)
            raise

    def _reserve(self, team, limit, estimate, provider, model, reservation_id):
        with self._transaction() as conn:
            day = self._today(conn)
            conn.execute(
                "INSERT INTO gateway_budget_accounts(team, period_start, token_limit) "
                "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (team, day, limit),
            )
            account = conn.execute(
                "SELECT * FROM gateway_budget_accounts "
                "WHERE team=%s AND period_start=%s FOR UPDATE",
                (team, day),
            ).fetchone()
            self._policy(account, limit)
            existing = conn.execute(
                "SELECT * FROM gateway_budget_reservations WHERE id=%s", (reservation_id,)
            ).fetchone()
            if existing:
                if (
                    existing["team"],
                    existing["period_start"],
                    existing["estimated_tokens"],
                    existing["provider"],
                    existing["model"],
                ) != (team, day, estimate, provider, model):
                    raise ProviderError(
                        409, "reservation_conflict", "Reservation parameters differ."
                    )
                return existing
            if account["consumed_tokens"] + account["reserved_tokens"] + estimate > limit:
                raise ProviderError(
                    429,
                    "team_budget_exhausted",
                    "Daily token budget has insufficient available capacity.",
                )
            conn.execute(
                "UPDATE gateway_budget_accounts SET reserved_tokens=reserved_tokens+%s "
                "WHERE team=%s AND period_start=%s",
                (estimate, team, day),
            )
            return conn.execute(
                "INSERT INTO gateway_budget_reservations"
                "(id, team, period_start, estimated_tokens, provider, model) "
                "VALUES (%s,%s,%s,%s,%s,%s) RETURNING *",
                (reservation_id, team, day, estimate, provider, model),
            ).fetchone()

    def _locked_reservation(self, conn, reservation_id):
        row = conn.execute(
            "SELECT * FROM gateway_budget_reservations WHERE id=%s", (reservation_id,)
        ).fetchone()
        if row is None:
            raise ProviderError(404, "reservation_not_found", "Reservation does not exist.")
        # All mutations lock the account before the reservation to avoid deadlocks.
        conn.execute(
            "SELECT 1 FROM gateway_budget_accounts WHERE team=%s AND period_start=%s FOR UPDATE",
            (row["team"], row["period_start"]),
        )
        return conn.execute(
            "SELECT * FROM gateway_budget_reservations WHERE id=%s FOR UPDATE", (reservation_id,)
        ).fetchone()

    async def dispatch(self, reservation_id: UUID):
        await self._run(self._dispatch, reservation_id)

    def _dispatch(self, reservation_id):
        with self._transaction() as conn:
            row = self._locked_reservation(conn, reservation_id)
            if row["state"] != "reserved":
                raise ProviderError(
                    409,
                    "reservation_already_dispatched",
                    "This reservation cannot dispatch another attempt.",
                )
            conn.execute(
                "UPDATE gateway_budget_reservations SET state='dispatched', "
                "updated_at=clock_timestamp() WHERE id=%s",
                (reservation_id,),
            )

    async def uncertain(self, reservation_id: UUID, reason: str):
        await self._run(self._uncertain, reservation_id, reason)

    def _uncertain(self, reservation_id, reason):
        with self._transaction() as conn:
            row = self._locked_reservation(conn, reservation_id)
            if row["state"] == "settled":
                return
            conn.execute(
                "UPDATE gateway_budget_reservations SET state='uncertain', reason=%s, "
                "updated_at=clock_timestamp() WHERE id=%s",
                (reason, reservation_id),
            )

    async def settle(
        self,
        reservation_id: UUID,
        actual: int,
        *,
        actor: str = "gateway",
        evidence: str | None = None,
    ):
        if type(actual) is not int or not 0 <= actual <= 9_000_000_000_000_000:
            raise ValueError("Actual usage must be a nonnegative integer within ledger bounds.")
        if not actor.strip():
            raise ValueError("Settlement requires an actor identity.")
        if actor != "gateway" and (not evidence or not evidence.strip()):
            raise ValueError("Operator settlement requires evidence.")
        return await self._run(self._settle, reservation_id, actual, actor, evidence)

    def _settle(self, reservation_id, actual, actor, evidence):
        with self._transaction() as conn:
            row = self._locked_reservation(conn, reservation_id)
            if row["state"] == "settled":
                if row["actual_tokens"] != actual:
                    raise ProviderError(
                        409, "settlement_conflict", "Reservation was settled with different usage."
                    )
                return row
            allowed = ("dispatched", "uncertain") if actor == "gateway" else ("uncertain",)
            if row["state"] not in allowed:
                raise ProviderError(
                    409, "reservation_active", "Reservation must finish before settlement."
                )
            conn.execute(
                "UPDATE gateway_budget_accounts SET reserved_tokens=reserved_tokens-%s, "
                "consumed_tokens=consumed_tokens+%s "
                "WHERE team=%s AND period_start=%s",
                (row["estimated_tokens"], actual, row["team"], row["period_start"]),
            )
            result = conn.execute(
                "UPDATE gateway_budget_reservations SET state='settled', actual_tokens=%s, "
                "reason=NULL, updated_at=clock_timestamp() "
                "WHERE id=%s RETURNING *",
                (actual, reservation_id),
            ).fetchone()
            conn.execute(
                "INSERT INTO gateway_budget_audit(reservation_id, action, actor, evidence) "
                "VALUES (%s,'settled',%s,%s)",
                (
                    reservation_id,
                    actor,
                    evidence or "Completed provider response with validated usage",
                ),
            )
            return result

    async def recover(self, reservation_id: UUID, actor: str, evidence: str):
        if not actor.strip() or actor == "gateway" or not evidence.strip():
            raise ValueError(
                "Recovery requires an operator identity and evidence of worker termination."
            )
        await self._run(self._recover, reservation_id, actor, evidence)

    def _recover(self, reservation_id, actor, evidence):
        with self._transaction() as conn:
            row = self._locked_reservation(conn, reservation_id)
            if row["state"] == "settled":
                raise ProviderError(409, "reservation_settled", "Reservation is already settled.")
            conn.execute(
                "UPDATE gateway_budget_reservations SET state='uncertain', "
                "reason='operator_recovery', updated_at=clock_timestamp() WHERE id=%s",
                (reservation_id,),
            )
            conn.execute(
                "INSERT INTO gateway_budget_audit(reservation_id, action, actor, evidence) "
                "VALUES (%s,'recovered',%s,%s)",
                (reservation_id, actor, evidence),
            )

    async def reservation(self, team: str, reservation_id: UUID):
        return await self._run(self._reservation, team, reservation_id)

    def _reservation(self, team, reservation_id):
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM gateway_budget_reservations WHERE id=%s AND team=%s",
                (reservation_id, team),
            ).fetchone()
            if row is None:
                raise ProviderError(404, "reservation_not_found", "Reservation does not exist.")
            return row

    async def summary(self, team: str, limit: int):
        return await self._run(self._summary, team, limit)

    async def pending(self, team: str):
        return await self._run(self._pending, team)

    def _pending(self, team):
        with self._transaction() as conn:
            return conn.execute(
                "SELECT * FROM gateway_budget_reservations "
                "WHERE team=%s AND state <> 'settled' ORDER BY created_at LIMIT 100",
                (team,),
            ).fetchall()

    def _summary(self, team, limit):
        with self._transaction() as conn:
            day = self._today(conn)
            row = conn.execute(
                "SELECT * FROM gateway_budget_accounts WHERE team=%s AND period_start=%s",
                (team, day),
            ).fetchone()
            if row is None:
                row = {
                    "team": team,
                    "period_start": day,
                    "token_limit": limit,
                    "reserved_tokens": 0,
                    "consumed_tokens": 0,
                }
            self._policy(row, limit)
            balance = row["token_limit"] - row["reserved_tokens"] - row["consumed_tokens"]
            return {
                **row,
                "available_tokens": max(0, balance),
                "over_budget_tokens": max(0, -balance),
                "timezone": "UTC",
            }
