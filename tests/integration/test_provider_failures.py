"""Transport fault matrix; no live provider credentials or calls."""

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient
from test_streaming import AUTH, BODY, ByteStream, chunk, event, make_app, response, values

from llm_gateway.observability.requests import RequestMetrics, RequestMiddleware


@pytest.mark.parametrize("provider", ["groq", "openrouter"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "failure,code",
    [
        (httpx.ConnectTimeout, "provider_timeout"),
        (httpx.ReadTimeout, "provider_timeout"),
        (httpx.WriteTimeout, "provider_timeout"),
        (httpx.PoolTimeout, "provider_timeout"),
        (httpx.ConnectError, "provider_unavailable"),
        (httpx.RemoteProtocolError, "provider_unavailable"),
    ],
)
def test_transport_failure_matrix(provider, stream, failure, code):
    calls = []

    def upstream(request):
        calls.append(request)
        raise failure("sensitive-provider-details")

    with TestClient(make_app(upstream)) as client:
        result = client.post(
            "/v1/chat/completions",
            headers=AUTH,
            json={**BODY, "provider": provider, "stream": stream},
        )
    assert result.json()["error"]["code"] == code
    assert result.json()["error"]["request_id"] == result.headers["x-request-id"]
    assert "sensitive" not in result.text
    assert len(calls) == 1


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.RemoteProtocolError])
@pytest.mark.parametrize("provider", ["groq", "openrouter"])
def test_interrupted_stream_is_closed_and_traceable(provider, failure):
    stream = ByteStream([event(chunk("partial"))], failure)
    calls = []

    def upstream(request):
        calls.append(request)
        return response(stream)

    with TestClient(make_app(upstream)) as client:
        result = client.post(
            "/v1/chat/completions", headers=AUTH, json={**BODY, "provider": provider}
        )
    error = values(result.text)[-1]["error"]
    assert error["request_id"] == result.headers["x-request-id"]
    assert "upstream-private" not in result.text
    assert result.text.count("data: [DONE]") == 1
    assert stream.closed and len(calls) == 1


def test_disconnect_after_terminal_body_is_not_a_client_cancellation():
    async def scenario():
        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            await receive()

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        metrics = RequestMetrics()
        middleware = RequestMiddleware(app, metrics=metrics, deadline_seconds=10)
        await middleware({"type": "http", "path": "/test"}, receive, send)
        assert metrics.requests.labels("unmatched", "none", "200", "success")._value.get() == 1

    asyncio.run(scenario())


def test_retry_after_does_not_forward_arbitrary_provider_content():
    with TestClient(
        make_app(
            lambda request: httpx.Response(429, headers={"retry-after": "provider-private-detail"})
        )
    ) as client:
        result = client.post("/v1/chat/completions", headers=AUTH, json=BODY)
    assert "retry-after" not in result.headers


def test_invalid_json_body_is_closed():
    stream = ByteStream([b'{"private":'])
    with TestClient(make_app(lambda request: httpx.Response(200, stream=stream))) as client:
        result = client.post("/v1/chat/completions", headers=AUTH, json={**BODY, "stream": False})
    assert result.json()["error"]["code"] == "invalid_provider_response"
    assert stream.closed
