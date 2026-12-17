"""Explicit failure, single-attempt routing, deadline and observation contracts."""

import asyncio
import hashlib
import json
import logging
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient

from llm_gateway.api.streaming import ChatStreamingResponse
from llm_gateway.core.settings import Settings
from llm_gateway.main import create_app
from llm_gateway.observability.requests import RequestContext, current
from llm_gateway.providers.stream import ProviderStream
from llm_gateway.schemas.chat import ChatRequest

KEY = "resilience-test-key"
AUTH = {"Authorization": f"Bearer {KEY}"}
BODY = {"messages": [{"role": "user", "content": "private-prompt"}]}


def settings(**overrides):
    return Settings(
        _env_file=None,
        **{
            "teams": {
                "test": {
                    "api_key_sha256": hashlib.sha256(KEY.encode()).hexdigest(),
                    "allowed_providers": ["groq", "openrouter"],
                }
            },
            "groq_api_key": "groq-private-key",
            "openrouter_api_key": "router-private-key",
            **overrides,
        },
    )


def completion():
    return {
        "id": "test",
        "created": 1,
        "object": "chat.completion",
        "model": "test",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "secret-answer"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    }


def chunk():
    return (
        "data: "
        + json.dumps(
            {
                "id": "test",
                "created": 1,
                "object": "chat.completion.chunk",
                "model": "test",
                "choices": [{"index": 0, "delta": {"content": "partial"}, "finish_reason": None}],
            }
        )
        + "\n\n"
    ).encode()


@pytest.mark.parametrize("provider", ["groq", "openrouter"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "status,code",
    [
        (400, "provider_rejected_request"),
        (401, "provider_authentication_failed"),
        (429, "provider_rate_limited"),
        (500, "provider_error"),
    ],
)
def test_errors_never_retry_or_switch_providers(provider, stream, status, code):
    calls = []

    def upstream(request):
        calls.append(request.url.host)
        return httpx.Response(
            status, json={"secret": "upstream-private"}, headers={"Retry-After": "7"}
        )

    with TestClient(create_app(settings(), transport=httpx.MockTransport(upstream))) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=AUTH,
            json={**BODY, "provider": provider, "stream": stream},
        )
    assert response.json()["error"]["code"] == code
    assert len(calls) == 1
    assert calls[0] == ("api.groq.com" if provider == "groq" else "openrouter.ai")
    assert "upstream-private" not in response.text
    assert UUID(response.headers["x-request-id"])
    if status == 429:
        assert response.headers["retry-after"] == "7"


@pytest.mark.parametrize("stream", [False, True])
def test_total_deadline_before_headers_cancels_single_attempt(stream):
    calls = []
    cancelled = []

    async def upstream(request):
        calls.append(request)
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.append(True)

    app = create_app(
        settings(request_deadline_seconds=0.05), transport=httpx.MockTransport(upstream)
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions", json={**BODY, "stream": stream}, headers=AUTH
        )
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "request_deadline_exceeded"
    assert len(calls) == len(cancelled) == 1


def test_deadline_bounds_endless_heartbeat_stream_and_closes_connection():
    class Endless(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield chunk()
            while True:
                await asyncio.sleep(0.005)
                yield b": heartbeat\n\n"

        async def aclose(self):
            self.closed = True

    stream = Endless()
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    app = create_app(
        settings(request_deadline_seconds=0.05), transport=httpx.MockTransport(upstream)
    )
    with TestClient(app) as client:
        response = client.post("/v1/chat/completions", json={**BODY, "stream": True}, headers=AUTH)
        metrics = client.get("/metrics/").text
    assert response.status_code == 200
    assert "partial" in response.text and "request_deadline_exceeded" in response.text
    assert response.text.count("data: [DONE]") == 1
    assert stream.closed and len(calls) == 1
    assert 'outcome="error",provider="groq",route="/v1/chat/completions",status="200"} 1' in metrics
    assert "gateway_stream_first_content_seconds_count" in metrics


def test_request_ids_metrics_and_logs_exclude_secrets_and_unbounded_paths(caplog):
    app = create_app(
        settings(),
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=completion())),
    )
    with caplog.at_level(logging.INFO, logger="uvicorn.error"), TestClient(app) as client:
        one = client.post("/v1/chat/completions", json=BODY, headers=AUTH)
        two = client.post("/v1/chat/completions", json=BODY, headers=AUTH)
        client.get("/private-arbitrary-path")
        metrics = client.get("/metrics/").text
        assert client.get("/readyz").status_code == 200
    assert one.headers["x-request-id"] != two.headers["x-request-id"]
    assert 'gateway_confirmed_tokens_total{provider="groq"} 6.0' in metrics
    for secret in ["private-prompt", "secret-answer", "groq-private-key", "private-arbitrary-path"]:
        assert secret not in caplog.text and secret not in metrics
    assert one.headers["x-request-id"] in caplog.text


def test_readiness_reports_missing_configuration_without_provider_probe():
    with TestClient(create_app(settings(groq_api_key=""))) as client:
        assert client.get("/healthz").status_code == 200
        result = client.get("/readyz")
    assert result.status_code == 503
    assert result.json()["checks"]["configuration"] == "unavailable"


def test_breaker_dependency_failure_is_explicit_without_provider_call():
    def upstream(request):
        pytest.fail("Must not dispatch when circuit admission is unavailable")

    app = create_app(
        settings(
            circuit_enabled=True, redis_url="redis://127.0.0.1:1/0", redis_timeout_seconds=0.05
        ),
        transport=httpx.MockTransport(upstream),
    )
    with TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=BODY, headers=AUTH)
        assert client.get("/readyz").status_code == 503
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "circuit_store_unavailable"


@pytest.mark.parametrize("mode", ["disconnect", "slow_delivery"])
def test_client_failures_do_not_mark_provider_unhealthy(mode):
    async def run():
        class Bytes(httpx.AsyncByteStream):
            closed = False

            async def __aiter__(self):
                yield chunk()
                await asyncio.Event().wait()

            async def aclose(self):
                self.closed = True

        raw = Bytes()

        class Provider:
            async def open_stream(self, request):
                return ProviderStream(
                    httpx.Response(200, stream=raw, headers={"content-type": "text/event-stream"})
                )

        delivered = asyncio.Event()

        async def send(message):
            if b"partial" in message.get("body", b""):
                delivered.set()
                if mode == "slow_delivery":
                    await asyncio.Event().wait()

        async def receive():
            await delivered.wait()
            if mode == "disconnect":
                return {"type": "http.disconnect"}
            await asyncio.Event().wait()

        context = RequestContext(0.05)
        token = current.set(context)
        try:
            response = ChatStreamingResponse(
                Provider(), ChatRequest(**BODY, stream=True), "groq", "test"
            )
            await asyncio.wait_for(response({}, receive, send), 1)
            assert raw.closed
            assert context.provider_outcome == "neutral"
            if mode == "slow_delivery":
                assert context.error == "request_deadline_exceeded"
            else:
                assert context.disconnected
        finally:
            current.reset(token)

    asyncio.run(run())


def test_circuit_feedback_failure_is_visible_and_never_replays(caplog):
    calls = []

    class Permit:
        async def finish(self, outcome):
            raise OSError("private-connection-details")

    class Breaker:
        async def acquire(self, *args):
            return Permit()

    def upstream(request):
        calls.append(request)
        return httpx.Response(200, json=completion())

    app = create_app(settings(), transport=httpx.MockTransport(upstream))
    with caplog.at_level(logging.ERROR, logger="uvicorn.error"), TestClient(app) as client:
        app.state.circuit = Breaker()
        response = client.post("/v1/chat/completions", json=BODY, headers=AUTH)
        metrics = client.get("/metrics/").text
    assert response.status_code == 200 and len(calls) == 1
    assert "gateway_circuit_feedback_errors_total 1.0" in metrics
    assert "circuit_feedback_failed" in caplog.text
    assert "private-connection-details" not in caplog.text
