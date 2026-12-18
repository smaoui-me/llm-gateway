"""Opt-in manual tracing. No global provider, baggage, payloads or exception recording."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

active = ContextVar("gateway_tracing", default=None)


class Tracing:
    def __init__(self, settings, exporter=None):
        self.settings = settings
        self.provider = None
        self.tracer = None
        if not settings.tracing_enabled:
            return
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

        if exporter is None:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            exporter = OTLPSpanExporter(endpoint=str(settings.tracing_endpoint), timeout=2)
        self.provider = TracerProvider(
            resource=Resource({"service.name": settings.tracing_service_name}),
            sampler=ParentBased(TraceIdRatioBased(settings.tracing_sample_ratio)),
            shutdown_on_exit=False,
        )
        self.provider.add_span_processor(
            BatchSpanProcessor(
                exporter,
                max_queue_size=512,
                max_export_batch_size=128,
                schedule_delay_millis=1000,
                export_timeout_millis=3000,
            )
        )
        self.tracer = self.provider.get_tracer("llm_gateway")

    def shutdown(self):
        if self.provider is not None:
            self.provider.shutdown()


@contextmanager
def span(name):
    runtime = active.get()
    if runtime is None or runtime.tracer is None:
        yield None
        return
    from opentelemetry.trace import SpanKind, StatusCode

    with runtime.tracer.start_as_current_span(
        name,
        kind=SpanKind.CLIENT if name.startswith("gateway.provider.") else SpanKind.INTERNAL,
        record_exception=False,
        set_status_on_exception=False,
    ) as operation:
        try:
            yield operation
            if name == "gateway.streaming":
                from llm_gateway.observability.requests import current

                context = current.get()
                if context and (context.error or context.disconnected):
                    operation.set_status(StatusCode.ERROR)
                    operation.set_attribute(
                        "gateway.outcome", "disconnected" if context.disconnected else "error"
                    )
        except BaseException as exc:
            # Exception messages/stacks can contain credentials or user content.
            import anyio

            from llm_gateway.providers.base import ProviderError

            operation.set_status(StatusCode.ERROR)
            operation.set_attribute(
                "gateway.cancelled", isinstance(exc, anyio.get_cancelled_exc_class())
            )
            operation.set_attribute(
                "gateway.error_code",
                exc.code if isinstance(exc, ProviderError) else "operation_failed",
            )
            raise


def traced(name):
    def decorate(function):
        @wraps(function)
        async def wrapper(*args, **kwargs):
            with span(name):
                return await function(*args, **kwargs)

        return wrapper

    return decorate


def trace_id():
    if active.get() is None:
        return None
    from opentelemetry.trace import get_current_span

    context = get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None


def provider_headers():
    runtime = active.get()
    if runtime is None or not runtime.settings.tracing_propagate_to_provider:
        return {}
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    headers = {}
    TraceContextTextMapPropagator().inject(headers)
    return {key: value for key, value in headers.items() if key == "traceparent"}


class TracingMiddleware:
    def __init__(self, app, *, state):
        self.app, self.state = app, state

    async def __call__(self, scope, receive, send):
        runtime = getattr(self.state, "tracing", None)
        if scope["type"] != "http" or runtime is None or runtime.tracer is None:
            return await self.app(scope, receive, send)
        from opentelemetry.trace import SpanKind, StatusCode
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        # Deliberately exclude baggage, tracestate, query strings and all other headers.
        carrier = {
            key.decode("ascii").lower(): value.decode("ascii", errors="ignore")
            for key, value in scope.get("headers", [])
            if key.lower() == b"traceparent"
        }
        parent = TraceContextTextMapPropagator().extract(carrier)
        token = active.set(runtime)
        try:
            with runtime.tracer.start_as_current_span(
                "gateway.request",
                context=parent,
                kind=SpanKind.SERVER,
                record_exception=False,
                set_status_on_exception=False,
            ) as request_span:

                async def observe_send(message):
                    if message["type"] == "http.response.start":
                        status = message["status"]
                        request_span.set_attribute("http.response.status_code", status)
                        if status >= 400:
                            request_span.set_status(StatusCode.ERROR)
                    await send(message)

                try:
                    await self.app(scope, receive, observe_send)
                except BaseException:
                    request_span.set_status(StatusCode.ERROR)
                    request_span.set_attribute("gateway.aborted", True)
                    raise
                finally:
                    route = getattr(scope.get("route"), "path", "unmatched")
                    request_span.set_attribute("http.route", route)
        finally:
            active.reset(token)


def annotate_request(context, outcome):
    if active.get() is None:
        return
    from opentelemetry.trace import StatusCode, get_current_span

    request_span = get_current_span()
    for key, value in {
        "request_id": context.id,
        "provider": context.provider,
        "outcome": outcome,
        "attempts": context.attempts,
    }.items():
        request_span.set_attribute("gateway." + key, value)
    if context.error:
        request_span.set_attribute("gateway.error_code", context.error)
    if outcome != "success":
        request_span.set_status(StatusCode.ERROR)
