"""Per-request context and bounded-label metrics; never log request/response bodies."""

import json
import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

import anyio
from prometheus_client import (
    CollectorRegistry,
    Counter,
    GCCollector,
    Histogram,
    PlatformCollector,
    ProcessCollector,
)

from llm_gateway.observability.tracing import annotate_request, trace_id

logger = logging.getLogger("uvicorn.error")
if TYPE_CHECKING:
    from llm_gateway.resilience.circuit import Permit


@dataclass
class RequestContext:
    deadline_seconds: float
    id: str = field(default_factory=lambda: str(uuid4()))
    started: float = field(default_factory=monotonic)
    provider: str = "none"
    error: str | None = None
    provider_outcome: str = "neutral"
    permit: "Permit | None" = None
    attempts: int = 0
    disconnected: bool = False
    response_complete: bool = False
    usage: int | None = None
    first_content_seconds: float | None = None

    def remaining(self):
        return max(0, self.started + self.deadline_seconds - monotonic())


current: ContextVar[RequestContext | None] = ContextVar("gateway_request", default=None)


def mark_error(code: str):
    if context := current.get():
        context.error = code


class RequestMetrics:
    def __init__(self):
        self.registry = CollectorRegistry()
        GCCollector(registry=self.registry)
        PlatformCollector(registry=self.registry)
        ProcessCollector(registry=self.registry)
        self.requests = Counter(
            "gateway_requests_total",
            "Completed HTTP requests, including stream errors",
            ["route", "provider", "status", "outcome"],
            registry=self.registry,
        )
        self.latency = Histogram(
            "gateway_request_duration_seconds",
            "Request lifetime including cleanup",
            ["route", "provider"],
            registry=self.registry,
        )
        self.first_content = Histogram(
            "gateway_stream_first_content_seconds",
            "Time until first content is ready to send",
            ["provider"],
            registry=self.registry,
        )
        self.tokens = Counter(
            "gateway_confirmed_tokens_total",
            "Provider-confirmed completed usage",
            ["provider"],
            registry=self.registry,
        )
        self.attempts = Counter(
            "gateway_provider_attempts_total",
            "Dispatched provider attempts",
            ["provider", "outcome"],
            registry=self.registry,
        )
        self.circuit_feedback_errors = Counter(
            "gateway_circuit_feedback_errors_total",
            "Failed circuit outcome writes",
            registry=self.registry,
        )


class RequestMiddleware:
    def __init__(self, app, *, metrics, deadline_seconds):
        self.app = app
        self.metrics = metrics
        self.deadline_seconds = deadline_seconds

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        context = RequestContext(self.deadline_seconds)
        token = current.set(context)
        status = 500
        disconnected = False

        async def observe_receive():
            nonlocal disconnected
            message = await receive()
            disconnected |= message["type"] == "http.disconnect" and not context.response_complete
            return message

        async def observe_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message = {
                    **message,
                    "headers": [
                        *message.get("headers", []),
                        (b"x-request-id", context.id.encode()),
                    ],
                }
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                context.response_complete = True

        try:
            await self.app(scope, observe_receive, observe_send)
        except BaseException as exc:
            if isinstance(exc, anyio.get_cancelled_exc_class()):
                context.disconnected = True
            else:
                context.error = context.error or "internal_error"
            raise
        finally:
            try:
                if context.permit is not None:
                    # A response may already be sent. A failed outcome write is observable,
                    # never a reason to replay the provider call or alter its token ledger.
                    with anyio.move_on_after(2, shield=True) as cleanup:
                        try:
                            await context.permit.finish(
                                context.provider_outcome if context.attempts else "not_dispatched"
                            )
                        except Exception:
                            self.metrics.circuit_feedback_errors.inc()
                            logger.error("circuit_feedback_failed request_id=%s", context.id)
                    if cleanup.cancel_called:
                        self.metrics.circuit_feedback_errors.inc()
                        logger.error("circuit_feedback_timeout request_id=%s", context.id)
                route = getattr(scope.get("route"), "path", "unmatched")
                if route == "unmatched" and scope["path"].startswith("/metrics/"):
                    route = "/metrics/"
                outcome = "error" if context.error or status >= 400 else "success"
                if disconnected or context.disconnected:
                    outcome = "disconnected"
                elapsed = monotonic() - context.started
                annotate_request(context, outcome)
                self.metrics.requests.labels(route, context.provider, str(status), outcome).inc()
                self.metrics.latency.labels(route, context.provider).observe(elapsed)
                if context.first_content_seconds is not None:
                    self.metrics.first_content.labels(context.provider).observe(
                        context.first_content_seconds
                    )
                if context.usage is not None:
                    self.metrics.tokens.labels(context.provider).inc(context.usage)
                if context.attempts:
                    self.metrics.attempts.labels(context.provider, context.provider_outcome).inc(
                        context.attempts
                    )
                if route != "/metrics/":
                    logger.info(
                        "gateway_request %s",
                        json.dumps(
                            {
                                "request_id": context.id,
                                "trace_id": trace_id(),
                                "route": route,
                                "provider": context.provider,
                                "status": status,
                                "outcome": outcome,
                                "error_code": context.error,
                                "duration_seconds": round(elapsed, 6),
                                "confirmed_tokens": context.usage,
                                "attempts": context.attempts,
                            }
                        ),
                    )
            finally:
                current.reset(token)
