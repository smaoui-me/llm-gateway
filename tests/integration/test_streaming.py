import asyncio
import hashlib
import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from llm_gateway.api.streaming import ChatStreamingResponse
from llm_gateway.core.settings import Settings
from llm_gateway.main import create_app
from llm_gateway.providers.stream import MAX_EVENT_CHARS
from llm_gateway.schemas.chat import ChatRequest

KEY = "stream-team-key"
AUTH = {"Authorization": f"Bearer {KEY}"}
BODY = {"messages": [{"role": "user", "content": "Hello"}], "stream": True}
USAGE = {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}


def make_app(handler, **overrides):
    return create_app(
        Settings(
            _env_file=None,
            **{
                "groq_api_key": "provider-secret",
                "openrouter_api_key": "router-secret",
                "groq_model": "test-model",
                "openrouter_model": "openrouter/free",
                "teams": {
                    "demo": {
                        "api_key_sha256": hashlib.sha256(KEY.encode()).hexdigest(),
                        "allowed_providers": ["groq", "openrouter"],
                    }
                },
                **overrides,
            },
        ),
        transport=httpx.MockTransport(handler),
    )


def chunk(content=None, finish=None, usage=None, groq_usage=False, empty_choices=False):
    result = {
        "id": "stream-test",
        "created": 1,
        "object": "chat.completion.chunk",
        "model": "served-model",
        "choices": []
        if empty_choices
        else [
            {
                "index": 0,
                "delta": {"content": content},
                "finish_reason": finish,
            }
        ],
    }
    if usage is not None:
        result["x_groq" if groq_usage else "usage"] = {"usage": usage} if groq_usage else usage
    return result


def event(value):
    return ("data: " + json.dumps(value, ensure_ascii=False) + "\n\n").encode()


DONE = b"data: [DONE]\n\n"


class ByteStream(httpx.AsyncByteStream):
    def __init__(self, pieces, failure=None):
        self.pieces = pieces
        self.failure = failure
        self.closed = False

    async def __aiter__(self):
        for piece in self.pieces:
            yield piece
        if self.failure:
            raise self.failure("upstream-private-message")

    async def aclose(self):
        await asyncio.sleep(0)  # Cleanup must survive cancellation.
        self.closed = True


def response(stream):
    return httpx.Response(200, stream=stream, headers={"Content-Type": "text/event-stream"})


def values(text):
    return [
        json.loads(line[6:])
        for line in text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]


@pytest.mark.parametrize("provider", ["groq", "openrouter"])
@pytest.mark.parametrize("fragment", [1, 7, 10000])
def test_chunks_unicode_usage_and_framing(provider, fragment, caplog):
    usage = chunk(usage=USAGE, groq_usage=provider == "groq", empty_choices=True)
    raw = (
        b": private heartbeat\r\n\r\n"
        + event(chunk("Hello 🌍"))
        + event(chunk(finish="stop"))
        + event(usage)
        + DONE
    ).replace(b"\n", b"\r\n")
    stream = ByteStream([raw[i : i + fragment] for i in range(0, len(raw), fragment)])
    calls = []

    def upstream(request):
        calls.append(request)
        payload = json.loads(request.content)
        assert payload["stream"] is True
        assert payload["stream_options"] == {"include_usage": True}
        assert "provider" not in payload
        return response(stream)

    with (
        caplog.at_level(logging.INFO, logger="uvicorn.error"),
        TestClient(make_app(upstream)) as client,
    ):
        result = client.post(
            "/v1/chat/completions", json={**BODY, "provider": provider}, headers=AUTH
        )
    assert result.status_code == 200
    assert result.headers["content-type"].startswith("text/event-stream")
    assert result.headers["x-gateway-provider"] == provider
    assert result.headers["x-accel-buffering"] == "no"
    assert result.headers["cache-control"] == "no-cache"
    assert "content-length" not in result.headers
    assert values(result.text)[0]["choices"][0]["delta"]["content"] == "Hello 🌍"
    assert values(result.text)[-1]["usage"] == USAGE
    assert result.text.endswith(DONE.decode())
    assert "private" not in result.text
    assert "x_groq" not in result.text
    assert stream.closed and len(calls) == 1
    summary = json.loads(
        next(
            r.message.removeprefix("gateway_stream ")
            for r in caplog.records
            if r.message.startswith("gateway_stream ")
        )
    )
    assert summary["usage"] == USAGE
    assert summary["outcome"] == "completed"
    assert "Hello" not in caplog.text and "provider-secret" not in caplog.text


@pytest.mark.parametrize(
    "tail,code",
    [
        (b"", "incomplete_stream"),
        (b"data: {bad json}\n\n", "invalid_provider_response"),
        (event({"error": {"message": "provider-secret"}}), "provider_stream_error"),
        (event(chunk(finish="error")), "provider_stream_error"),
        (event({"choices": []}), "invalid_provider_response"),
        (DONE, "incomplete_stream"),
        (b"data: " + b"x" * (MAX_EVENT_CHARS + 1), "invalid_provider_response"),
        (event({**chunk("bad"), "model": "different-model"}), "invalid_provider_response"),
    ],
)
def test_partial_stream_errors_are_safe_and_never_retried(tail, code):
    stream = ByteStream([event(chunk("partial")), tail])
    calls = []

    def upstream(request):
        calls.append(request)
        return response(stream)

    with TestClient(make_app(upstream)) as client:
        result = client.post("/v1/chat/completions", json=BODY, headers=AUTH)
    assert result.status_code == 200  # Headers already sent.
    assert values(result.text)[0]["choices"][0]["delta"]["content"] == "partial"
    assert values(result.text)[-1]["error"]["code"] == code
    assert result.text.count("[DONE]") == 1
    assert "provider-secret" not in result.text
    assert stream.closed and len(calls) == 1


@pytest.mark.parametrize(
    "failure,code",
    [(httpx.ReadTimeout, "provider_timeout"), (httpx.ReadError, "provider_unavailable")],
)
def test_read_failure_after_headers(failure, code):
    stream = ByteStream([event(chunk("partial"))], failure=failure)
    with TestClient(make_app(lambda r: response(stream))) as client:
        result = client.post("/v1/chat/completions", json=BODY, headers=AUTH)
    assert values(result.text)[-1]["error"]["code"] == code
    assert "upstream-private-message" not in result.text
    assert stream.closed


@pytest.mark.parametrize("status,expected", [(429, 429), (401, 502), (500, 502)])
def test_pre_stream_status_is_json_and_connection_closed(status, expected):
    stream = ByteStream([b"provider-secret"])
    with TestClient(
        make_app(lambda r: httpx.Response(status, stream=stream, headers={"Retry-After": "7"}))
    ) as client:
        result = client.post("/v1/chat/completions", json=BODY, headers=AUTH)
    assert result.status_code == expected
    assert result.headers["content-type"] == "application/json"
    assert "provider-secret" not in result.text
    if status == 429:
        assert result.headers["retry-after"] == "7"
    assert stream.closed


def test_wrong_content_type_rejected_before_headers():
    stream = ByteStream([b"private"])
    with TestClient(make_app(lambda r: httpx.Response(200, stream=stream))) as client:
        result = client.post("/v1/chat/completions", json=BODY, headers=AUTH)
    assert result.status_code == 502
    assert result.json()["error"]["code"] == "invalid_provider_response"
    assert stream.closed


def test_missing_usage_is_unknown_and_length_is_valid_finish(caplog):
    stream = ByteStream([event(chunk("short", finish="length")), DONE])
    with (
        caplog.at_level(logging.INFO, logger="uvicorn.error"),
        TestClient(make_app(lambda r: response(stream))) as client,
    ):
        result = client.post("/v1/chat/completions", json=BODY, headers=AUTH)
    assert not any("error" in v for v in values(result.text))
    assert '"usage": null' in caplog.text
    assert '"outcome": "completed"' in caplog.text


@pytest.mark.parametrize(
    "headers,overrides,status",
    [
        ({}, {}, 401),
        (AUTH, {"groq_api_key": ""}, 503),
        (
            AUTH,
            {
                "default_provider": "openrouter",
                "teams": {
                    "demo": {
                        "api_key_sha256": hashlib.sha256(KEY.encode()).hexdigest(),
                        "allowed_providers": ["groq"],
                    }
                },
            },
            403,
        ),
    ],
)
def test_streaming_keeps_auth_and_permissions(headers, overrides, status):
    def upstream(request):
        pytest.fail("Provider must not be contacted")

    with TestClient(make_app(upstream, **overrides)) as client:
        result = client.post("/v1/chat/completions", json=BODY, headers=headers)
    assert result.status_code == status


@pytest.mark.parametrize("mode", ["finish", "disconnect", "send_error", "cancel"])
@pytest.mark.parametrize("spec_version", ["2.0", "2.4"])
def test_actual_asgi_delivery_is_incremental_and_cleanup_survives_disconnect(mode, spec_version):
    async def run():
        first_delivered = asyncio.Event()
        blocked = asyncio.Event()
        calls = []

        class ControlledStream(ByteStream):
            async def __aiter__(self):
                yield event(chunk("first"))
                # A buffering implementation would deadlock here.
                await first_delivered.wait()
                if mode != "finish":
                    blocked.set()
                    await asyncio.Event().wait()
                yield event(chunk("second", finish="stop"))
                yield DONE

        stream = ControlledStream([])

        def upstream(request):
            calls.append(request)
            return response(stream)

        application = make_app(upstream)
        events = []
        body_sent = False

        async def receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {
                    "type": "http.request",
                    "body": json.dumps(BODY).encode(),
                    "more_body": False,
                }
            if mode == "disconnect":
                await blocked.wait()
                return {"type": "http.disconnect"}
            await asyncio.Event().wait()

        async def send(message):
            events.append(message)
            if b"first" in message.get("body", b""):
                first_delivered.set()
                if mode == "send_error":
                    raise OSError("client socket closed")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": spec_version},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/chat/completions",
            "raw_path": b"/v1/chat/completions",
            "query_string": b"",
            "headers": [
                (b"content-type", b"application/json"),
                (b"authorization", f"Bearer {KEY}".encode()),
            ],
            "client": ("127.0.0.1", 1),
            "server": ("test", 80),
        }
        async with application.router.lifespan_context(application):
            task = asyncio.create_task(application(scope, receive, send))
            if mode == "cancel":
                await asyncio.wait_for(blocked.wait(), 2)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await asyncio.wait_for(task, 2)
        assert stream.closed and len(calls) == 1
        assert first_delivered.is_set()
        body = b"".join(e.get("body", b"") for e in events)
        assert (b"[DONE]" in body) == (mode == "finish")

    asyncio.run(run())


def test_disconnect_while_waiting_for_upstream_headers():
    async def run():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        class WaitingProvider:
            async def open_stream(self, request):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

        async def receive():
            await started.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            pytest.fail("No response should be sent after disconnect")

        result = ChatStreamingResponse(WaitingProvider(), ChatRequest(**BODY), "groq", "demo")
        await asyncio.wait_for(result({"type": "http"}, receive, send), 2)
        assert cancelled.is_set()

    asyncio.run(run())


@pytest.mark.parametrize("failure,status", [(httpx.ConnectTimeout, 504), (httpx.ConnectError, 502)])
def test_stream_connection_errors_before_headers(failure, status):
    def upstream(request):
        raise failure("private connection detail")

    with TestClient(make_app(upstream)) as client:
        result = client.post("/v1/chat/completions", json=BODY, headers=AUTH)
    assert result.status_code == status
    assert result.headers["content-type"] == "application/json"
    assert "private" not in result.text


def test_multiline_sse_and_repeated_finish_on_usage_frame():
    first = event(chunk("first")).replace(b', "created"', b',\ndata: "created"')
    stream = ByteStream(
        [first, event(chunk(finish="stop")), event(chunk("", finish="stop", usage=USAGE)), DONE]
    )
    with TestClient(make_app(lambda r: response(stream))) as client:
        result = client.post("/v1/chat/completions", json=BODY, headers=AUTH)
    assert values(result.text)[0]["choices"][0]["delta"]["content"] == "first"
    assert values(result.text)[-1]["usage"] == USAGE
    assert not any("error" in v for v in values(result.text))
    assert stream.closed


def test_concurrent_stream_usage_is_not_shared(caplog):
    async def run():
        streams = []

        async def upstream(request):
            await asyncio.sleep(0)
            count = int(json.loads(request.content)["messages"][0]["content"])
            usage = {"prompt_tokens": count, "completion_tokens": 1, "total_tokens": count + 1}
            stream = ByteStream([event(chunk(str(count), finish="stop", usage=usage)), DONE])
            streams.append(stream)
            return response(stream)

        application = make_app(upstream)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application), base_url="http://test", headers=AUTH
            ) as client:
                replies = await asyncio.gather(
                    *[
                        client.post(
                            "/v1/chat/completions",
                            json={**BODY, "messages": [{"role": "user", "content": str(i)}]},
                        )
                        for i in range(10)
                    ]
                )
        assert [values(r.text)[0]["usage"]["prompt_tokens"] for r in replies] == list(range(10))
        assert all(s.closed for s in streams)

    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        asyncio.run(run())
    summaries = [
        json.loads(r.message.removeprefix("gateway_stream "))
        for r in caplog.records
        if r.message.startswith("gateway_stream ")
    ]
    assert sorted(s["usage"]["prompt_tokens"] for s in summaries) == list(range(10))
