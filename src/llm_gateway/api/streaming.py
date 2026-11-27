"""Own the upstream connection for the entire ASGI response lifetime."""

import json
import logging

import anyio
from fastapi.responses import JSONResponse, Response, StreamingResponse

from llm_gateway.budgets.attempt import BudgetAttempt
from llm_gateway.providers.base import Provider, ProviderError
from llm_gateway.providers.stream import encode_event
from llm_gateway.schemas.chat import ChatRequest

logger = logging.getLogger("uvicorn.error")


class ChatStreamingResponse(Response):
    media_type = "text/event-stream"

    def __init__(
        self,
        provider: Provider,
        body: ChatRequest,
        name: str,
        team: str,
        *,
        headers: dict[str, str] | None = None,
        budget: BudgetAttempt | None = None,
    ):
        super().__init__(content=b"")
        self.provider = provider
        self.body_request = body
        self.name = name
        self.team = team
        self.limit_headers = headers or {}
        self.budget = budget

    async def __call__(self, scope, receive, send):
        stream = None
        outcome = "disconnected"
        try:
            async with anyio.create_task_group() as tasks:

                async def produce():
                    nonlocal stream, outcome
                    try:
                        try:
                            if self.budget:
                                await self.budget.dispatch()
                            stream = await self.provider.open_stream(self.body_request)
                        except ProviderError as exc:
                            outcome = "error"
                            headers = {**self.limit_headers, **exc.headers}
                            if exc.retry_after:
                                headers["Retry-After"] = exc.retry_after
                            await JSONResponse(
                                {"error": {"code": exc.code, "message": exc.message}},
                                status_code=exc.status,
                                headers=headers,
                            )(scope, receive, send)
                            return

                        async def events():
                            async for event in stream.events():
                                if event == b"data: [DONE]\n\n" and self.budget:
                                    usage = stream.usage if stream.outcome == "completed" else None
                                    try:
                                        await self.budget.finish(usage)
                                    except ProviderError as exc:
                                        yield encode_event(
                                            {"error": {"code": exc.code, "message": exc.message}}
                                        )
                                yield event

                        await StreamingResponse(
                            events(),
                            media_type="text/event-stream",
                            headers={
                                **self.limit_headers,
                                "X-Gateway-Provider": self.name,
                                "Cache-Control": "no-cache",
                                "X-Accel-Buffering": "no",
                            },
                        ).stream_response(send)
                        outcome = stream.outcome
                    except OSError:
                        # ASGI servers may signal disconnect through send(), not receive().
                        outcome = "disconnected"
                    finally:
                        tasks.cancel_scope.cancel()

                tasks.start_soon(produce)
                while True:
                    if (await receive())["type"] == "http.disconnect":
                        tasks.cancel_scope.cancel()
                        break
        finally:
            try:
                if stream is not None:
                    with anyio.move_on_after(5, shield=True):
                        await stream.aclose()
            finally:
                if self.budget:
                    # Complete usage remains authoritative even if sending DONE failed.
                    if stream and stream.outcome == "completed" and stream.usage:
                        self.budget.actual = stream.usage.total_tokens
                    await self.budget.cleanup()
            # Usage is per request, never shared between concurrent streams. Missing is unknown.
            logger.info(
                "gateway_stream %s",
                json.dumps(
                    {
                        "team": self.team,
                        "provider": self.name,
                        "outcome": outcome,
                        "model": stream.model if stream else None,
                        "usage": stream.usage.model_dump() if stream and stream.usage else None,
                    }
                ),
            )
