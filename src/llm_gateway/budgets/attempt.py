"""Own one reservation through dispatch, response, cancellation and settlement."""

import logging

import anyio

from llm_gateway.budgets.store import BudgetStore
from llm_gateway.observability.tracing import traced
from llm_gateway.providers.base import ProviderError
from llm_gateway.schemas.chat import Usage

logger = logging.getLogger(__name__)


class BudgetAttempt:
    def __init__(self, store: BudgetStore, reservation: dict):
        self.store = store
        self.id = reservation["id"]
        self.actual: int | None = None
        self.finalized = False

    @property
    def headers(self):
        return {"X-Budget-Reservation-ID": str(self.id)}

    @traced("gateway.budget.dispatch")
    async def dispatch(self):
        await self.store.dispatch(self.id)

    @traced("gateway.budget.settlement")
    async def finish(self, usage: Usage | None):
        if self.finalized:
            return
        if usage is not None:
            self.actual = usage.total_tokens
        try:
            if self.actual is None:
                await self.store.uncertain(self.id, "final_usage_unavailable")
            else:
                await self.store.settle(self.id, self.actual)
            self.finalized = True
        except ProviderError as exc:
            logger.error(
                "budget_settlement_pending reservation_id=%s confirmed_total_tokens=%s",
                self.id,
                self.actual,
            )
            raise ProviderError(
                503,
                "budget_settlement_pending",
                "Provider attempt ended but accounting is unresolved. "
                "Inspect the reservation before retrying.",
                headers=self.headers,
            ) from exc

    async def cleanup(self):
        if self.finalized:
            return
        # A cancelled request must not abandon a settlement transaction or free
        # an unknown charge. Failure leaves its durable reservation held.
        with anyio.move_on_after(10, shield=True):
            try:
                await self.finish(None)
            except ProviderError:
                logger.error("budget_reconciliation_required reservation_id=%s", self.id)
