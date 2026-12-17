from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from llm_gateway.api.streaming import ChatStreamingResponse
from llm_gateway.budgets.attempt import BudgetAttempt
from llm_gateway.core.auth import authenticate
from llm_gateway.limits.redis import estimated_tokens
from llm_gateway.observability.requests import current
from llm_gateway.providers.base import ProviderError
from llm_gateway.schemas.chat import ChatRequest, ChatResponse

router = APIRouter(prefix="/v1", tags=["chat"])


@router.post(
    "/chat/completions",
    response_model=ChatResponse,
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
)
async def chat_completions(
    body: ChatRequest,
    request: Request,
    response: Response,
    team: Annotated[str, Depends(authenticate)],
):
    name, adapter = request.app.state.router.select(body, team)
    adapter.validate(body)
    context = current.get()
    if context:
        context.provider = name
        if context.remaining() <= 0:
            raise ProviderError(504, "request_deadline_exceeded", "Request deadline exceeded.")
    if request.app.state.circuit is not None:
        permit = await request.app.state.circuit.acquire(
            name,
            str(getattr(request.app.state.settings, f"{name}_base_url")),
            getattr(request.app.state.settings, f"{name}_model"),
        )
        context.permit = permit
    headers = {}
    limiter = request.app.state.rate_limiter
    if limiter is not None:
        policy = request.app.state.settings.teams[team].limits
        headers = await limiter.acquire(team, policy, estimated_tokens(body))
    budget = None
    if context and context.remaining() <= 0:
        raise ProviderError(
            504, "request_deadline_exceeded", "Deadline exceeded during admission.", headers=headers
        )
    policy = request.app.state.settings.teams[team].budget
    if policy is not None:
        store = request.app.state.budget_store
        try:
            reservation = await store.reserve(
                team,
                policy.daily_tokens,
                estimated_tokens(body),
                name,
                body.model or getattr(request.app.state.settings, f"{name}_model"),
            )
        except ProviderError as exc:
            exc.headers.update(headers)
            raise
        budget = BudgetAttempt(store, reservation)
        headers.update(budget.headers)
    if body.stream:
        return ChatStreamingResponse(adapter, body, name, team, headers=headers, budget=budget)
    try:
        if budget:
            await budget.dispatch()
        result = await adapter.complete(body)
        if budget:
            await budget.finish(result.usage)
    except ProviderError as exc:
        exc.headers.update(headers)
        raise
    finally:
        if budget:
            await budget.cleanup()
    response.headers.update(headers)
    response.headers["X-Gateway-Provider"] = name
    return result
