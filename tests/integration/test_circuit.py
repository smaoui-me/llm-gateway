"""Real Redis state sharing, single recovery probe, and stale outcome fencing."""

import asyncio
import os
from uuid import uuid4

import httpx
import pytest
from test_resilience import AUTH, BODY, completion, settings

from llm_gateway.limits.redis import redis_client
from llm_gateway.main import create_app
from llm_gateway.providers.base import ProviderError
from llm_gateway.resilience.circuit import CircuitBreaker

pytestmark = pytest.mark.redis


@pytest.fixture
def redis_url():
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("Set TEST_REDIS_URL to test real circuit coordination")
    return url


def test_distributed_recovery_allows_one_probe_and_fences_stale_results(redis_url):
    async def run():
        config = settings(
            circuit_namespace=f"test:circuit:{uuid4().hex}", circuit_failure_threshold=2
        )
        first_redis, second_redis = redis_client(redis_url), redis_client(redis_url)
        first, second = CircuitBreaker(first_redis, config), CircuitBreaker(second_redis, config)
        key = first.key("groq", "endpoint", "model")
        try:
            stale = await first.acquire("groq", "endpoint", "model")
            for breaker in (first, second):
                permit = await breaker.acquire("groq", "endpoint", "model")
                await permit.finish("failure")
            await stale.finish("success")  # Cannot close a newer epoch.
            with pytest.raises(ProviderError, match="temporarily unavailable"):
                await first.acquire("groq", "endpoint", "model")
            # Deterministically expire only this test circuit's cooldown.
            await first_redis.hset(key, "until", 1)

            async def acquire(index):
                try:
                    return await (first if index % 2 else second).acquire(
                        "groq", "endpoint", "model"
                    )
                except ProviderError as exc:
                    assert exc.code == "provider_circuit_open"
                    return None

            permits = [p for p in await asyncio.gather(*(acquire(i) for i in range(100))) if p]
            assert len(permits) == 1
            await permits[0].finish("success")
            permit = await second.acquire("groq", "endpoint", "model")
            await permit.finish("neutral")
        finally:
            await first_redis.delete(key)
            await first_redis.aclose()
            await second_redis.aclose()

    asyncio.run(run())


def test_abandoned_probe_recovers_and_policy_conflict_fails_closed(redis_url):
    async def run():
        config = settings(
            circuit_namespace=f"test:circuit:{uuid4().hex}", circuit_failure_threshold=1
        )
        redis = redis_client(redis_url)
        breaker = CircuitBreaker(redis, config)
        key = breaker.key("groq", "endpoint", "model")
        try:
            permit = await breaker.acquire("groq", "endpoint", "model")
            await permit.finish("failure")
            await redis.hset(key, "until", 1)
            abandoned = await breaker.acquire("groq", "endpoint", "model")
            await redis.hset(key, "until", 1)
            replacement = await breaker.acquire("groq", "endpoint", "model")
            await abandoned.finish("success")
            with pytest.raises(ProviderError):
                await breaker.acquire("groq", "endpoint", "model")
            await replacement.finish("neutral")
            assert int(await redis.hget(key, "until")) > 1
            different = CircuitBreaker(
                redis, config.model_copy(update={"circuit_failure_threshold": 3})
            )
            with pytest.raises(ProviderError) as exc:
                await different.acquire("groq", "endpoint", "model")
            assert exc.value.code == "circuit_policy_conflict"
        finally:
            await redis.delete(key)
            await redis.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("status", [400, 401, 429, 500])
def test_gateway_workers_share_circuit_and_never_switch_provider(redis_url, status):
    async def run():
        calls = []
        healthy = False

        def upstream(request):
            calls.append(request.url.host)
            return httpx.Response(200, json=completion()) if healthy else httpx.Response(status)

        config = settings(
            circuit_enabled=True,
            circuit_failure_threshold=1,
            redis_url=redis_url,
            circuit_namespace=f"test:circuit:{uuid4().hex}",
        )
        first = create_app(config, transport=httpx.MockTransport(upstream))
        second = create_app(config, transport=httpx.MockTransport(upstream))
        async with first.router.lifespan_context(first), second.router.lifespan_context(second):
            key = first.state.circuit.key("groq", str(config.groq_base_url), config.groq_model)
            try:
                async with (
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=first), base_url="http://test"
                    ) as a,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=second), base_url="http://test"
                    ) as b,
                ):
                    await a.post("/v1/chat/completions", json=BODY, headers=AUTH)
                    response = await b.post("/v1/chat/completions", json=BODY, headers=AUTH)
                    if status == 500:
                        assert response.status_code == 503
                        assert response.json()["error"]["code"] == "provider_circuit_open"
                        assert len(calls) == 1
                        await first.state.redis.hset(key, "until", 1)
                        healthy = True
                        assert (
                            await b.post("/v1/chat/completions", json=BODY, headers=AUTH)
                        ).status_code == 200
                    else:
                        assert len(calls) == 2
                    assert all(host == "api.groq.com" for host in calls)
            finally:
                await first.state.redis.delete(key)

    asyncio.run(run())
