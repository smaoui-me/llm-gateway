from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from llm_gateway.providers.groq import ProviderError
from llm_gateway.schemas.chat import ChatRequest, ChatResponse

router = APIRouter(prefix="/v1", tags=["chat"])


@router.post("/chat/completions", response_model=ChatResponse)
async def chat_completions(body: ChatRequest, request: Request):
    try:
        return await request.app.state.groq.complete(body)
    except ProviderError as exc:
        headers = {"Retry-After": exc.retry_after} if exc.retry_after else None
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"code": exc.code, "message": exc.message}},
            headers=headers,
        )
