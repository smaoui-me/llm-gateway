from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from llm_gateway.api.streaming import ChatStreamingResponse
from llm_gateway.core.auth import authenticate
from llm_gateway.limits.redis import estimated_tokens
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
    headers = {}
    limiter = request.app.state.rate_limiter
    if limiter is not None:
        policy = request.app.state.settings.teams[team].limits
        headers = await limiter.acquire(team, policy, estimated_tokens(body))
    if body.stream:
        return ChatStreamingResponse(adapter, body, name, team, headers=headers)
    try:
        result = await adapter.complete(body)
    except ProviderError as exc:
        exc.headers.update(headers)
        raise
    response.headers.update(headers)
    response.headers["X-Gateway-Provider"] = name
    return result
