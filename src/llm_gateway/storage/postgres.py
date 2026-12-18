"""Non-abandoning database workers with bounded pools and transaction timeouts."""

import logging
from contextlib import contextmanager
from functools import partial

import anyio
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from llm_gateway.providers.base import ProviderError

logger = logging.getLogger(__name__)


class PostgresStore:
    error_code = "storage_unavailable"
    error_message = "Storage is temporarily unavailable."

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

    async def _run(self, operation, *args):
        try:
            # Do not abandon an in-flight transaction when its caller is cancelled.
            with anyio.fail_after(self.timeout):
                return await anyio.to_thread.run_sync(
                    partial(operation, *args), limiter=self.slots, abandon_on_cancel=False
                )
        except (psycopg.Error, PoolTimeout, TimeoutError) as exc:
            logger.error("%s error_type=%s", self.error_code, type(exc).__name__)
            raise ProviderError(503, self.error_code, self.error_message) from exc

    @contextmanager
    def _transaction(self):
        with self.pool.connection() as conn, conn.transaction():
            conn.execute("SET LOCAL lock_timeout = '2s'")
            conn.execute("SET LOCAL statement_timeout = '5s'")
            yield conn
