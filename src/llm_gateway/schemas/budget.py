from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel


class BudgetSummary(BaseModel):
    team: str
    period_start: date
    timezone: Literal["UTC"]
    token_limit: int
    reserved_tokens: int
    consumed_tokens: int
    available_tokens: int
    over_budget_tokens: int


class BudgetReservation(BaseModel):
    id: UUID
    team: str
    period_start: date
    estimated_tokens: int
    actual_tokens: int | None
    state: Literal["reserved", "dispatched", "uncertain", "settled"]
    provider: str
    model: str
    reason: str | None
    created_at: datetime
    updated_at: datetime
