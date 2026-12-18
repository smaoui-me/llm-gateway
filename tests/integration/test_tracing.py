import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from test_resilience import AUTH, BODY, completion, settings
from test_streaming import DONE, ByteStream, chunk, event, response

from llm_gateway.main import create_app

PARENT = "00-12345678901234567890123456789012-1234567890123456-01"


@pytest.mark.parametrize("propagate", [False, True])
@pytest.mark.parametrize("stream", [False, True])
def test_trace_parent_span_boundaries_and_sensitive_data(propagate, stream):
    exporter = InMemorySpanExporter()
    requests = []

    def handler(request):
        requests.append(request)
        if stream:
            return response(
                ByteStream([event(chunk("secret-answer")), event(chunk(finish="stop")), DONE])
            )
        return httpx.Response(200, json=completion())

    app = create_app(
        settings(
            tracing_enabled=True,
            tracing_sample_ratio=1,
            tracing_endpoint="http://127.0.0.1:4318/v1/traces",
            tracing_propagate_to_provider=propagate,
        ),
        transport=httpx.MockTransport(handler),
        trace_exporter=exporter,
    )
    with TestClient(app) as client:
        result = client.post(
            "/v1/chat/completions?private-query=secret",
            headers={
                **AUTH,
                "traceparent": PARENT,
                "baggage": "secret-baggage=value",
                "tracestate": "secret=private-state",
            },
            json={**BODY, "stream": stream},
        )
        app.state.tracing.provider.force_flush()
        spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "gateway.request")
    assert root.parent.span_id == int("1234567890123456", 16)
    assert all(s.context.trace_id == int(PARENT.split("-")[1], 16) for s in spans)
    assert root.attributes["gateway.request_id"] == result.headers["x-request-id"]
    assert "gateway.authentication" in {s.name for s in spans}
    assert ("traceparent" in requests[0].headers) == propagate
    if propagate:
        child = next(s for s in spans if s.name.startswith("gateway.provider."))
        assert requests[0].headers["traceparent"].split("-")[2] == f"{child.context.span_id:016x}"
    assert "baggage" not in requests[0].headers
    assert "tracestate" not in requests[0].headers
    serialized = json.dumps([s.to_json() for s in spans])
    for secret in [
        "private-prompt",
        "secret-answer",
        "private-key",
        "private-query",
        "secret-baggage",
        "private-state",
        AUTH["Authorization"],
    ]:
        assert secret not in serialized
    assert all(not s.events for s in spans)


def test_trace_error_is_sanitized_and_invalid_context_is_ignored():
    exporter = InMemorySpanExporter()

    def fail(request):
        raise httpx.ReadTimeout("https://secret:key@provider/?prompt=secret")

    app = create_app(
        settings(
            tracing_enabled=True,
            tracing_sample_ratio=1,
            tracing_endpoint="http://127.0.0.1:4318/v1/traces",
        ),
        transport=httpx.MockTransport(fail),
        trace_exporter=exporter,
    )
    with TestClient(app) as client:
        result = client.post(
            "/v1/chat/completions", headers={**AUTH, "traceparent": "invalid"}, json=BODY
        )
        app.state.tracing.provider.force_flush()
        spans = exporter.get_finished_spans()
    assert result.status_code == 504
    root = next(s for s in spans if s.name == "gateway.request")
    assert root.parent is None
    assert root.attributes["gateway.error_code"] == "provider_timeout"
    assert root.status.status_code.name == "ERROR"
    assert "secret" not in str([s.to_json() for s in spans])


def test_tracing_disabled_does_not_export_or_propagate():
    exporter = InMemorySpanExporter()
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=completion())

    with TestClient(
        create_app(settings(), transport=httpx.MockTransport(handler), trace_exporter=exporter)
    ) as client:
        assert (
            client.post(
                "/v1/chat/completions", headers={**AUTH, "traceparent": PARENT}, json=BODY
            ).status_code
            == 200
        )
    assert not exporter.get_finished_spans()
    assert "traceparent" not in calls[0].headers


@pytest.mark.postgres
def test_cancelled_stream_keeps_trace_context_through_budget_cleanup(database_url):
    async def scenario():
        exporter = InMemorySpanExporter()
        opened = asyncio.Event()
        closed = asyncio.Event()

        class PendingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                opened.set()
                yield event(chunk("private-answer"))
                await asyncio.sleep(60)

            async def aclose(self):
                closed.set()

        config = settings(
            tracing_enabled=True,
            tracing_sample_ratio=1,
            tracing_endpoint="http://127.0.0.1:4318/v1/traces",
            database_url=database_url,
        )
        from llm_gateway.core.settings import BudgetPolicy

        config.teams["test"].budget = BudgetPolicy(daily_tokens=1000)
        app = create_app(
            config,
            transport=httpx.MockTransport(lambda r: response(PendingStream())),
            trace_exporter=exporter,
        )
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://test"
            ) as c:
                task = asyncio.create_task(
                    c.post(
                        "/v1/chat/completions",
                        headers={**AUTH, "traceparent": PARENT},
                        json={**BODY, "stream": True, "max_completion_tokens": 16},
                    )
                )
                await asyncio.wait_for(opened.wait(), 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            app.state.tracing.provider.force_flush()
            spans = exporter.get_finished_spans()
            assert closed.is_set()
            assert all(s.context.trace_id == int(PARENT.split("-")[1], 16) for s in spans)
            names = {s.name for s in spans}
            assert {
                "gateway.budget.reservation",
                "gateway.budget.dispatch",
                "gateway.budget.settlement",
                "gateway.streaming",
            } <= names
            root = next(s for s in spans if s.name == "gateway.request")
            assert root.attributes["gateway.outcome"] == "disconnected"
            assert root.status.status_code.name == "ERROR"
            assert "private-answer" not in str([s.to_json() for s in spans])

    asyncio.run(scenario())
