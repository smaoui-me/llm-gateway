from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request

from llm_gateway.core.auth import authenticate
from llm_gateway.providers.base import ProviderError
from llm_gateway.schemas.budget import BudgetReservation, BudgetSummary

router = APIRouter(prefix="/v1/budget", tags=["budget"])


def configured(request, team):
    policy = request.app.state.settings.teams[team].budget
    if policy is None:
        raise ProviderError(404, "budget_not_configured", "This team has no budget policy.")
    return request.app.state.budget_store, policy


@router.get("", response_model=BudgetSummary)
async def budget_summary(request: Request, team: Annotated[str, Depends(authenticate)]):
    store, policy = configured(request, team)
    return await store.summary(team, policy.daily_tokens)


@router.get("/reservations/{reservation_id}", response_model=BudgetReservation)
async def budget_reservation(
    reservation_id: UUID, request: Request, team: Annotated[str, Depends(authenticate)]
):
    store, _ = configured(request, team)
    return await store.reservation(team, reservation_id)
