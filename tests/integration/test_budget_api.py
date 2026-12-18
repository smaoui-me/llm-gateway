import asyncio
import hashlib
import os
from uuid import uuid4

import httpx
import pytest

from llm_gateway.api.streaming import ChatStreamingResponse
from llm_gateway.budgets.attempt import BudgetAttempt
from llm_gateway.budgets.store import BudgetStore
from llm_gateway.core.settings import RateLimitPolicy, Settings
from llm_gateway.limits.redis import redis_client
from llm_gateway.main import create_app
from llm_gateway.providers.base import ProviderError
from llm_gateway.providers.stream import ProviderStream, encode_event
from llm_gateway.schemas.chat import ChatRequest

pytestmark = pytest.mark.postgres
AUTH = {"Authorization": "Bearer budget-test-key"}
BODY = {"messages": [{"role": "user", "content": "Hi"}], "max_completion_tokens": 16}
USAGE = {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}


@pytest.mark.parametrize("stream", [False, True])
def test_generation_deadline_keeps_unknown_usage_held(database_url, budget_team, stream):
    async def run():
        calls = []

        async def upstream(request):
            calls.append(request)
            await asyncio.sleep(10)

        app = application(database_url, budget_team, upstream, request_deadline_seconds=0.5)
        async with app.router.lifespan_context(app):
            # Warm the pool before testing a short generation deadline.
            await app.state.budget_store.ready()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
            ) as client:
                reply = await client.post("/v1/chat/completions", json={**BODY, "stream": stream})
                assert reply.status_code == 504
                assert reply.json()["error"]["code"] == "request_deadline_exceeded"
                rid = reply.headers["x-budget-reservation-id"]
                row = (await client.get(f"/v1/budget/reservations/{rid}")).json()
                assert row["state"] == "uncertain" and row["actual_tokens"] is None
                summary = (await client.get("/v1/budget")).json()
                assert summary["reserved_tokens"] > 0 and summary["consumed_tokens"] == 0
                assert len(calls) == 1
                assert (await client.get("/readyz")).status_code == 200

    asyncio.run(run())


def test_open_circuit_rejects_before_reserving_budget(database_url, budget_team):
    redis_url = os.environ.get("TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("Set TEST_REDIS_URL for combined budget/circuit admission")

    async def run():
        def upstream(request):
            pytest.fail("An open circuit must not dispatch")

        app = application(
            database_url,
            budget_team,
            upstream,
            circuit_enabled=True,
            circuit_failure_threshold=1,
            circuit_namespace=f"test:circuit:{uuid4().hex}",
            redis_url=redis_url,
        )
        async with app.router.lifespan_context(app):
            breaker = app.state.circuit
            cfg = app.state.settings
            key = breaker.key("groq", str(cfg.groq_base_url), cfg.groq_model)
            try:
                permit = await breaker.acquire("groq", str(cfg.groq_base_url), cfg.groq_model)
                await permit.finish("failure")
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
                ) as client:
                    reply = await client.post("/v1/chat/completions", json=BODY)
                    assert reply.json()["error"]["code"] == "provider_circuit_open"
                    assert "x-budget-reservation-id" not in reply.headers
                    summary = (await client.get("/v1/budget")).json()
                    assert summary["reserved_tokens"] == summary["consumed_tokens"] == 0
            finally:
                await app.state.redis.delete(key)

    asyncio.run(run())


def application(url, team, handler, limit=1000, **overrides):
    return create_app(
        Settings(
            _env_file=None,
            database_url=url,
            groq_api_key="fake",
            groq_model="test-model",
            teams={
                team: {
                    "api_key_sha256": hashlib.sha256(b"budget-test-key").hexdigest(),
                    "allowed_providers": ["groq"],
                    "budget": {"daily_tokens": limit},
                }
            },
            **overrides,
        ),
        transport=httpx.MockTransport(handler),
    )


def provider_reply(stream=False, usage=USAGE, partial=False):
    if stream:
        chunk = {
            "id": "test",
            "created": 1,
            "model": "test-model",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "OK"}, "finish_reason": "stop"}],
            "usage": usage,
        }
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=encode_event(chunk) + (b"" if partial else b"data: [DONE]\n\n"),
        )
    return httpx.Response(
        200,
        json={
            "id": "test",
            "created": 1,
            "model": "test-model",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "OK"},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        },
    )


@pytest.mark.parametrize("stream", [False, True])
def test_usage_settled_before_success_and_budget_endpoints_authorized(
    database_url, budget_team, stream
):
    async def run():
        app = application(database_url, budget_team, lambda r: provider_reply(stream))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
            ) as client:
                reply = await client.post("/v1/chat/completions", json={**BODY, "stream": stream})
                assert reply.status_code == 200
                rid = reply.headers["x-budget-reservation-id"]
                row = (await client.get(f"/v1/budget/reservations/{rid}")).json()
                assert row["state"] == "settled" and row["actual_tokens"] == 5
                summary = (await client.get("/v1/budget")).json()
                assert summary["available_tokens"] == 995
                assert summary["reserved_tokens"] == 0
                denied = await client.get("/v1/budget", headers={"Authorization": "Bearer wrong"})
                assert denied.status_code == 401

    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True])
def test_budget_denial_never_calls_provider(database_url, budget_team, stream):
    async def run():
        def upstream(request):
            pytest.fail("Insufficient budget must not dispatch upstream")

        app = application(database_url, budget_team, upstream, limit=1)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
            ) as client:
                reply = await client.post("/v1/chat/completions", json={**BODY, "stream": stream})
                assert reply.status_code == 429
                assert reply.json()["error"]["code"] == "team_budget_exhausted"

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["missing_usage", "partial", "bad_usage", "provider_error"])
def test_uncertain_streams_hold_capacity_without_fabricating_usage(database_url, budget_team, mode):
    async def run():
        def upstream(request):
            if mode == "provider_error":
                return httpx.Response(500)
            usage = None if mode == "missing_usage" else USAGE
            if mode == "bad_usage":
                usage = {**USAGE, "total_tokens": 0}
            return provider_reply(True, usage, partial=mode == "partial")

        app = application(database_url, budget_team, upstream)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
            ) as client:
                reply = await client.post("/v1/chat/completions", json={**BODY, "stream": True})
                rid = reply.headers["x-budget-reservation-id"]
                row = (await client.get(f"/v1/budget/reservations/{rid}")).json()
                assert row["state"] == "uncertain" and row["actual_tokens"] is None
                summary = (await client.get("/v1/budget")).json()
                assert summary["reserved_tokens"] == 42 and summary["consumed_tokens"] == 0

    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["status", "timeout", "connection"])
def test_failed_provider_attempt_keeps_budget_exhausted(database_url, budget_team, stream, failure):
    async def run():
        calls = []

        def upstream(request):
            calls.append(request)
            if failure == "timeout":
                raise httpx.ReadTimeout("synthetic timeout", request=request)
            if failure == "connection":
                raise httpx.ConnectError("synthetic connection failure", request=request)
            return httpx.Response(500)

        app = application(database_url, budget_team, upstream, limit=42)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
            ) as client:
                reply = await client.post("/v1/chat/completions", json={**BODY, "stream": stream})
                assert reply.status_code == (504 if failure == "timeout" else 502)
                rid = reply.headers["x-budget-reservation-id"]
                row = (await client.get(f"/v1/budget/reservations/{rid}")).json()
                assert row["state"] == "uncertain" and row["actual_tokens"] is None
                summary = (await client.get("/v1/budget")).json()
                assert summary["reserved_tokens"] == 42
                assert summary["consumed_tokens"] == summary["available_tokens"] == 0
                denied = await client.post("/v1/chat/completions", json=BODY)
                assert denied.status_code == 429
                assert denied.json()["error"]["code"] == "team_budget_exhausted"
                assert len(calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True])
def test_database_outage_blocks_admission_without_a_fallback(database_url, budget_team, stream):
    async def run():
        def upstream(request):
            pytest.fail("Database outage must not dispatch upstream")

        # A real refused PostgreSQL connection, not a replacement storage implementation.
        from psycopg.conninfo import make_conninfo

        app = application(
            make_conninfo(database_url, port="1", connect_timeout="1"), budget_team, upstream
        )
        async with app.router.lifespan_context(app):
            app.state.budget_store.timeout = 0.3
            app.state.budget_store.pool.timeout = 0.3
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
            ) as client:
                reply = await client.post("/v1/chat/completions", json={**BODY, "stream": stream})
                assert reply.status_code == 503
                assert reply.json()["error"]["code"] == "budget_store_unavailable"
                assert "password" not in reply.text and "postgresql" not in reply.text
                assert (await client.get("/healthz")).status_code == 200

    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True])
def test_settlement_failure_is_visible_and_keeps_reservation(database_url, budget_team, stream):
    async def run():
        app = application(database_url, budget_team, lambda r: provider_reply(stream))
        async with app.router.lifespan_context(app):

            async def fail(*args, **kwargs):
                raise ProviderError(503, "budget_store_unavailable", "Unavailable")

            app.state.budget_store.settle = fail  # Fault injection only; real reserve/dispatch.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
            ) as client:
                reply = await client.post("/v1/chat/completions", json={**BODY, "stream": stream})
                if stream:
                    assert reply.status_code == 200 and "budget_settlement_pending" in reply.text
                    assert reply.text.count("[DONE]") == 1
                else:
                    assert reply.status_code == 503
                    assert reply.json()["error"]["code"] == "budget_settlement_pending"
                assert (await client.get("/v1/budget")).json()["reserved_tokens"] == 42

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["headers", "body", "close_failure"])
def test_stream_disconnect_closes_provider_and_holds_reservation(database_url, budget_team, phase):
    async def run():
        store = BudgetStore(database_url)
        await store.open()
        started, closed = asyncio.Event(), asyncio.Event()

        class BlockingBytes(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b": heartbeat\n\n"
                started.set()
                await asyncio.Event().wait()

            async def aclose(self):
                closed.set()
                if phase == "close_failure":
                    raise OSError("Simulated transport close failure")

        class Provider:
            async def open_stream(self, body):
                if phase == "headers":
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        closed.set()
                return ProviderStream(httpx.Response(200, stream=BlockingBytes()))

        async def receive():
            await started.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        try:
            reservation = await store.reserve(budget_team, 1000, 42, "groq", "model")
            response = ChatStreamingResponse(
                Provider(),
                ChatRequest(**BODY, stream=True),
                "groq",
                budget_team,
                budget=BudgetAttempt(store, reservation),
            )
            if phase == "close_failure":
                with pytest.raises(OSError):
                    await asyncio.wait_for(response({"type": "http"}, receive, send), 5)
            else:
                await asyncio.wait_for(response({"type": "http"}, receive, send), 5)
            row = await store.reservation(budget_team, reservation["id"])
            assert row["state"] == "uncertain" and closed.is_set()
            assert (await store.summary(budget_team, 1000))["reserved_tokens"] == 42
        finally:
            await store.close()

    asyncio.run(run())


def test_cancelled_json_request_keeps_unknown_charge(database_url, budget_team):
    async def run():
        started = asyncio.Event()

        async def upstream(request):
            started.set()
            await asyncio.Event().wait()

        app = application(database_url, budget_team, upstream)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
            ) as client:
                task = asyncio.create_task(client.post("/v1/chat/completions", json=BODY))
                await asyncio.wait_for(started.wait(), 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                summary = (await client.get("/v1/budget")).json()
                assert summary["reserved_tokens"] == 42 and summary["consumed_tokens"] == 0

    asyncio.run(run())


@pytest.mark.redis
@pytest.mark.parametrize("daily_limit", [1, 1000])
def test_rate_and_budget_admission_keep_separate_accounts(database_url, budget_team, daily_limit):
    redis_url = os.environ.get("TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("Set TEST_REDIS_URL for combined admission tests")

    async def run():
        calls = []

        def upstream(request):
            calls.append(request)
            return provider_reply()

        app = application(
            database_url,
            budget_team,
            upstream,
            limit=daily_limit,
            rate_limit_enabled=True,
            redis_url=redis_url,
            rate_limit_namespace="test-budget-rate:" + uuid4().hex,
        )
        app.state.settings.teams[budget_team].limits = RateLimitPolicy(
            requests_per_minute=1, request_burst=1
        )
        async with app.router.lifespan_context(app):
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://test",
                    headers=AUTH,
                ) as client:
                    invalid = await client.post(
                        "/v1/chat/completions", json={**BODY, "model": "wrong"}
                    )
                    assert invalid.status_code == 400
                    first = await client.post("/v1/chat/completions", json=BODY)
                    assert first.status_code == (429 if daily_limit == 1 else 200)
                    assert first.headers["x-ratelimit-remaining-requests"] == "0"
                    second = await client.post("/v1/chat/completions", json=BODY)
                    assert second.json()["error"]["code"] == "team_rate_limited"
                    summary = (await client.get("/v1/budget")).json()
                    assert summary["reserved_tokens"] == 0
                    assert summary["consumed_tokens"] == (0 if daily_limit == 1 else 5)
                    assert len(calls) == (0 if daily_limit == 1 else 1)
            finally:
                redis = redis_client(redis_url)
                await redis.delete(app.state.rate_limiter.key(budget_team))
                await redis.aclose()

    asyncio.run(run())
