from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from llm_gateway.api.streaming import ChatStreamingResponse
from llm_gateway.core.auth import authenticate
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
    if body.stream:
        name, adapter = request.app.state.router.select(body, team)
        return ChatStreamingResponse(adapter, body, name, team)
    provider, result = await request.app.state.router.complete(body, team)
    response.headers["X-Gateway-Provider"] = provider
    return result
