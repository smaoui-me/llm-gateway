"""Real Redis tests: Lua atomicity cannot be established by mocking Redis."""

import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest

from llm_gateway.core.settings import RateLimitPolicy, Settings
from llm_gateway.limits.redis import RedisRateLimiter, redis_client
from llm_gateway.main import create_app
from llm_gateway.providers.base import ProviderError

pytestmark = pytest.mark.redis


@pytest.fixture
def redis_url():
    value = os.environ.get("TEST_REDIS_URL")
    if not value:
        pytest.skip("Set TEST_REDIS_URL to run real Redis tests")
    return value


@asynccontextmanager
async def backend(url):
    namespace = f"test:llm-gateway:{uuid4().hex}"
    redis = redis_client(url, timeout=5)
    limiter = RedisRateLimiter(redis, namespace)
    await redis.ping()  # Explicitly configured but unreachable is a test failure.
    try:
        yield redis, limiter
    finally:
        await redis.delete(limiter.key("a"), limiter.key("b"))
        await redis.aclose()


async def attempt(limiter, team, policy, cost):
    try:
        await limiter.acquire(team, policy, cost)
        return True
    except ProviderError as exc:
        assert exc.status == 429
        assert int(exc.retry_after) >= 1
        return False


@pytest.mark.parametrize("dimension", ["requests", "tokens"])
def test_atomic_concurrent_admission_across_independent_clients(redis_url, dimension):
    async def run():
        async with backend(redis_url) as (redis, first):
            other = redis_client(redis_url, timeout=5)
            second = RedisRateLimiter(other, first.namespace)
            try:
                policy = RateLimitPolicy(
                    requests_per_minute=1,
                    tokens_per_minute=1,
                    request_burst=25 if dimension == "requests" else 1000,
                    token_burst=250 if dimension == "tokens" else 100_000,
                )
                results = await asyncio.gather(
                    *[attempt(first if i % 2 else second, "a", policy, 10) for i in range(300)]
                )
                assert sum(results) == 25
                state = await redis.hgetall(first.key("a"))
                assert int(float(state["requests"])) == policy.request_burst - 25
                assert int(float(state["tokens"])) == policy.token_burst - 250
                assert await redis.pttl(first.key("a")) > 0
            finally:
                await other.aclose()

    asyncio.run(run())


def test_denial_does_not_partially_charge_other_bucket_and_teams_are_isolated(redis_url):
    async def run():
        async with backend(redis_url) as (redis, limiter):
            policy = RateLimitPolicy(
                requests_per_minute=1, tokens_per_minute=1, request_burst=5, token_burst=10
            )
            await limiter.acquire("a", policy, 9)
            assert not await attempt(limiter, "a", policy, 9)
            assert int(float(await redis.hget(limiter.key("a"), "requests"))) == 4
            # A cheaper request can use the still-available request slot and token.
            await limiter.acquire("a", policy, 1)
            await limiter.acquire("b", policy, 10)

    asyncio.run(run())


def test_refill_uses_redis_time_and_caps_at_burst(redis_url):
    async def run():
        async with backend(redis_url) as (redis, limiter):
            policy = RateLimitPolicy(
                requests_per_minute=60, tokens_per_minute=600, request_burst=2, token_burst=20
            )
            await limiter.acquire("a", policy, 20)
            seconds, micros = await redis.time()
            now = seconds * 1000 + micros // 1000
            await redis.hset(
                limiter.key("a"), mapping={"requests": 0, "tokens": 0, "updated": now - 60_000}
            )
            result = await limiter.acquire("a", policy, 10)
            assert result["X-RateLimit-Remaining-Requests"] == "1"
            assert result["X-RateLimit-Remaining-Tokens"] == "10"

    asyncio.run(run())


def test_future_timestamp_cannot_create_extra_allowance(redis_url):
    async def run():
        async with backend(redis_url) as (redis, limiter):
            policy = RateLimitPolicy(request_burst=1)
            await limiter.acquire("a", policy, 1)
            seconds, micros = await redis.time()
            future = seconds * 1000 + micros // 1000 + 60_000
            await redis.hset(limiter.key("a"), "updated", future)
            assert not await attempt(limiter, "a", policy, 1)
            assert int(await redis.hget(limiter.key("a"), "updated")) == future

    asyncio.run(run())


def test_retry_after_allows_later_request(redis_url):
    async def run():
        async with backend(redis_url) as (_, limiter):
            policy = RateLimitPolicy(requests_per_minute=120, request_burst=1)
            await limiter.acquire("a", policy, 1)
            with pytest.raises(ProviderError) as caught:
                await limiter.acquire("a", policy, 1)
            assert caught.value.retry_after == "1"
            await asyncio.sleep(1.05)
            await limiter.acquire("a", policy, 1)

    asyncio.run(run())


def test_idle_expiry_restores_full_capacity(redis_url):
    async def run():
        async with backend(redis_url) as (redis, limiter):
            policy = RateLimitPolicy(
                requests_per_minute=600, tokens_per_minute=600, request_burst=1, token_burst=1
            )
            await limiter.acquire("a", policy, 1)
            assert 0 < await redis.pttl(limiter.key("a")) <= 200
            await asyncio.sleep(0.25)
            assert not await redis.exists(limiter.key("a"))
            await limiter.acquire("a", policy, 1)

    asyncio.run(run())


def test_policy_mismatch_fails_closed_without_resetting_allowance(redis_url):
    async def run():
        async with backend(redis_url) as (redis, limiter):
            await limiter.acquire("a", RateLimitPolicy(), 1)
            before = await redis.hgetall(limiter.key("a"))
            with pytest.raises(ProviderError) as caught:
                await limiter.acquire("a", RateLimitPolicy(request_burst=100), 1)
            assert caught.value.code == "rate_limit_policy_conflict"
            assert await redis.hgetall(limiter.key("a")) == before

    asyncio.run(run())


@pytest.mark.parametrize("streaming", [False, True])
def test_gateway_rejects_before_provider_for_both_response_modes(redis_url, streaming):
    async def run():
        async with backend(redis_url) as (_, limiter):
            calls = []

            def upstream(request):
                calls.append(request)
                if streaming:
                    import json

                    chunk = {
                        "id": "x",
                        "created": 1,
                        "model": "test-model",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {"index": 0, "delta": {"content": "OK"}, "finish_reason": "stop"}
                        ],
                    }
                    return httpx.Response(
                        200,
                        headers={"content-type": "text/event-stream"},
                        content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
                    )
                return httpx.Response(
                    200,
                    json={
                        "id": "x",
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
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                    },
                )

            settings = Settings(
                _env_file=None,
                groq_api_key="test",
                openrouter_api_key="test",
                teams={
                    "a": {
                        "api_key_sha256": hashlib.sha256(b"team-key").hexdigest(),
                        "allowed_providers": ["groq", "openrouter"],
                        "limits": {"requests_per_minute": 1, "request_burst": 1},
                    }
                },
                rate_limit_enabled=True,
                redis_url=redis_url,
                rate_limit_namespace=limiter.namespace,
            )
            app = create_app(settings, transport=httpx.MockTransport(upstream))
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://test",
                    headers={"Authorization": "Bearer team-key"},
                ) as client:
                    body = {"messages": [{"role": "user", "content": "Hi"}], "stream": streaming}
                    first = await client.post("/v1/chat/completions", json=body)
                    assert first.status_code == 200
                    assert first.headers["x-ratelimit-remaining-requests"] == "0"
                    second = await client.post(
                        "/v1/chat/completions", json={**body, "provider": "openrouter"}
                    )
                    assert second.status_code == 429
                    assert second.json()["error"]["code"] == "team_rate_limited"
                    assert int(second.headers["retry-after"]) > 0
                    assert len(calls) == 1

    asyncio.run(run())
