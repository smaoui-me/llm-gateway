"""Own the upstream connection for the entire ASGI response lifetime."""

import json
import logging

import anyio
from fastapi.responses import JSONResponse, Response, StreamingResponse

from llm_gateway.budgets.attempt import BudgetAttempt
from llm_gateway.observability.requests import current, mark_error
from llm_gateway.observability.tracing import traced
from llm_gateway.providers.base import Provider, ProviderError
from llm_gateway.providers.stream import encode_event, error_payload
from llm_gateway.resilience.circuit import FAILURES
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

    @traced("gateway.streaming")
    async def __call__(self, scope, receive, send):
        stream = None
        outcome = "disconnected"
        context = current.get()
        started = False
        delivery_interrupted = False
        provider_started = False

        async def tracked_send(message):
            nonlocal started, delivery_interrupted
            if message["type"] == "http.response.start":
                started = True
            try:
                await send(message)
            except BaseException:
                delivery_interrupted = True
                raise

        try:
            async with anyio.create_task_group() as tasks:

                async def run_response():
                    nonlocal stream, outcome, provider_started
                    try:
                        try:
                            if self.budget:
                                await self.budget.dispatch()
                            provider_started = True
                            stream = await self.provider.open_stream(self.body_request)
                        except ProviderError as exc:
                            outcome = "error"
                            mark_error(exc.code)
                            if context:
                                context.provider_outcome = (
                                    "failure" if exc.code in FAILURES else "neutral"
                                )
                            headers = {**self.limit_headers, **exc.headers}
                            if exc.retry_after:
                                headers["Retry-After"] = exc.retry_after
                            await JSONResponse(
                                error_payload(exc),
                                status_code=exc.status,
                                headers=headers,
                            )(scope, receive, tracked_send)
                            return

                        async def events():
                            async for event in stream.events():
                                if event == b"data: [DONE]\n\n" and self.budget:
                                    usage = stream.usage if stream.outcome == "completed" else None
                                    try:
                                        await self.budget.finish(usage)
                                    except ProviderError as exc:
                                        mark_error(exc.code)
                                        yield encode_event(error_payload(exc))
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
                        ).stream_response(tracked_send)
                        outcome = stream.outcome
                    except OSError:
                        # ASGI servers may signal disconnect through send(), not receive().
                        outcome = "disconnected"
                        if context and delivery_interrupted:
                            context.disconnected = True

                async def produce():
                    nonlocal outcome
                    try:
                        with anyio.fail_after(context.remaining() if context else None):
                            await run_response()
                    except TimeoutError:
                        outcome = "error"
                        code = "request_deadline_exceeded"
                        mark_error(code)
                        if (
                            context
                            and provider_started
                            and not delivery_interrupted
                            and (stream is None or stream.outcome != "completed")
                        ):
                            context.provider_outcome = "failure"
                        error = {
                            "error": {
                                "code": code,
                                "message": (
                                    "Generation deadline exceeded; inspect usage before retrying."
                                ),
                                "request_id": context.id if context else None,
                            }
                        }
                        # The expired generation scope is gone. Bound delivery of the error
                        # as well, since a slow or disconnected caller may not accept it.
                        with anyio.move_on_after(2):
                            try:
                                if started:
                                    await send(
                                        {
                                            "type": "http.response.body",
                                            "body": encode_event(error) + b"data: [DONE]\n\n",
                                            "more_body": False,
                                        }
                                    )
                                else:
                                    await JSONResponse(
                                        error, status_code=504, headers=self.limit_headers
                                    )(scope, receive, tracked_send)
                            except OSError:
                                outcome = "disconnected"
                    finally:
                        tasks.cancel_scope.cancel()

                tasks.start_soon(produce)
                while True:
                    if (await receive())["type"] == "http.disconnect":
                        if context and context.response_complete:
                            break
                        if context and not context.response_complete:
                            context.disconnected = True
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
                        "request_id": context.id if context else None,
                        "team": self.team,
                        "provider": self.name,
                        "outcome": outcome,
                        "model": stream.model if stream else None,
                        "usage": stream.usage.model_dump() if stream and stream.usage else None,
                    }
                ),
            )
