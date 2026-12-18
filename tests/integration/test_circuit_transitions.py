"""Redis-backed circuit matrix, including expiry and admission/recovery interactions."""

import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from time import monotonic
from uuid import uuid4

import httpx
import pytest
from test_resilience import AUTH, BODY, completion, settings

from llm_gateway.core.settings import RateLimitPolicy, TeamPolicy
from llm_gateway.limits.redis import redis_client
from llm_gateway.main import create_app
from llm_gateway.providers.base import ProviderError
from llm_gateway.resilience.circuit import CircuitBreaker

pytestmark = pytest.mark.redis


@pytest.fixture
def redis_url():
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("Set TEST_REDIS_URL for real circuit coordination")
    return url


@asynccontextmanager
async def breakers(url, **overrides):
    config = settings(circuit_namespace="test:circuit:" + uuid4().hex, **overrides)
    clients = [redis_client(url), redis_client(url)]
    pair = [CircuitBreaker(client, config) for client in clients]
    key = pair[0].key("groq", "endpoint", "model")
    try:
        yield pair, clients[0], key
    finally:
        await clients[0].delete(key)
        for client in clients:
            await client.aclose()


async def acquire(breaker):
    return await breaker.acquire("groq", "endpoint", "model")


async def expire_key(redis, key):
    await redis.pexpire(key, 10)
    deadline = monotonic() + 2
    while await redis.exists(key):
        assert monotonic() < deadline, "Redis key did not expire"
        await asyncio.sleep(0.01)


def test_closed_failure_threshold_success_reset_and_neutral_outcomes(redis_url):
    async def run():
        async with breakers(redis_url, circuit_failure_threshold=3) as (pair, redis, key):
            assert await redis.exists(key) == 0
            for outcome, expected in [
                ("failure", 1),
                ("neutral", 1),
                ("success", 0),
                ("failure", 1),
                ("failure", 2),
                ("failure", 3),
            ]:
                permit = await acquire(pair[expected % 2])
                await permit.finish(outcome)
                assert int(await redis.hget(key, "failures")) == expected
            with pytest.raises(ProviderError) as error:
                await acquire(pair[1])
            assert error.value.code == "provider_circuit_open"
            assert int(error.value.retry_after) > 0
            assert await redis.pttl(key) == -1  # State has no automatic key TTL.

    asyncio.run(run())


def test_legacy_state_requires_explicit_coordinated_upgrade(redis_url):
    async def run():
        async with breakers(redis_url) as (pair, redis, key):
            await acquire(pair[0])
            await redis.hset(key, "signature", pair[0].signature.replace("v2:", "v1:", 1))
            before = await redis.hgetall(key)
            with pytest.raises(ProviderError) as error:
                await acquire(pair[1])
            assert error.value.code == "circuit_policy_conflict"
            assert await redis.hgetall(key) == before

    asyncio.run(run())


def test_released_probe_remains_exclusive_and_old_feedback_is_ignored(redis_url):
    async def run():
        async with breakers(redis_url, circuit_failure_threshold=1) as (pair, redis, key):
            await (await acquire(pair[0])).finish("failure")
            await redis.hset(key, "until", 1)
            unused = await acquire(pair[0])
            await unused.finish("not_dispatched")
            assert int(await redis.hget(key, "until")) == 1
            results = await asyncio.gather(
                *(acquire(pair[i % 2]) for i in range(40)), return_exceptions=True
            )
            permits = [result for result in results if not isinstance(result, Exception)]
            errors = [result for result in results if isinstance(result, ProviderError)]
            assert len(permits) == 1 and len(errors) == 39
            assert all(error.code == "provider_circuit_open" for error in errors)
            before = await redis.hgetall(key)
            await unused.finish("success")
            assert await redis.hgetall(key) == before
            await permits[0].finish("success")

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["success", "failure", "neutral"])
def test_actual_cooldown_and_half_open_outcome(redis_url, outcome):
    async def run():
        async with breakers(
            redis_url, circuit_failure_threshold=1, circuit_cooldown_seconds=0.08
        ) as (pair, redis, key):
            await (await acquire(pair[0])).finish("failure")
            until = int(await redis.hget(key, "until"))
            # Let Redis decide admission atomically; expiry may occur between RPCs.
            deadline = monotonic() + 3
            while True:
                assert monotonic() < deadline, "Cooldown did not permit recovery"
                try:
                    probe = await acquire(pair[1])
                    break
                except ProviderError as error:
                    assert error.code == "provider_circuit_open"
                    assert int(error.retry_after) >= 1
                await asyncio.sleep(0.005)
            sec, micro = await redis.time()
            assert sec * 1000 + micro // 1000 >= until
            assert await redis.hget(key, "probe") == probe.token
            with pytest.raises(ProviderError):
                await acquire(pair[0])
            await probe.finish(outcome)
            if outcome == "success":
                assert int(await redis.hget(key, "until")) == 0
                assert int(await redis.hget(key, "failures")) == 0
                await acquire(pair[0])
            else:
                assert int(await redis.hget(key, "until")) > until
                assert await redis.hget(key, "probe") is None

    asyncio.run(run())


def test_concurrent_failures_open_once_and_ignore_old_completions(redis_url):
    async def run():
        async with breakers(redis_url, circuit_failure_threshold=3) as (pair, redis, key):
            permits = await asyncio.gather(*(acquire(pair[i % 2]) for i in range(40)))
            await asyncio.gather(*(permit.finish("failure") for permit in permits[:30]))
            assert int(await redis.hget(key, "failures")) == 3
            epoch = await redis.hget(key, "epoch")
            await asyncio.gather(*(permit.finish("success") for permit in permits[30:]))
            assert await redis.hget(key, "epoch") == epoch
            with pytest.raises(ProviderError):
                await acquire(pair[0])

    asyncio.run(run())


@pytest.mark.parametrize("recreate", [False, True])
@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_expired_state_cannot_be_recreated_or_changed_by_old_permit(redis_url, recreate, outcome):
    async def run():
        async with breakers(redis_url, circuit_failure_threshold=2) as (pair, redis, key):
            old = await acquire(pair[0])
            await expire_key(redis, key)
            if recreate:
                fresh = await acquire(pair[1])
                await fresh.finish("failure")
            before = await redis.hgetall(key)
            await old.finish(outcome)
            assert await redis.hgetall(key) == before

    asyncio.run(run())


def test_abandoned_probe_lease_replacement_is_fenced(redis_url):
    async def run():
        async with breakers(redis_url, circuit_failure_threshold=1) as (pair, redis, key):
            await (await acquire(pair[0])).finish("failure")
            await redis.hset(key, "until", 1)
            old = await acquire(pair[0])
            sec, micro = await redis.time()
            remaining = int(await redis.hget(key, "until")) - (sec * 1000 + micro // 1000)
            assert pair[0].lease - 2000 <= remaining <= pair[0].lease
            # Accelerate only this test lease, then race replacement contenders.
            await redis.hset(key, "until", 1)
            results = await asyncio.gather(
                *(acquire(pair[i % 2]) for i in range(40)), return_exceptions=True
            )
            permits = [item for item in results if not isinstance(item, Exception)]
            assert len(permits) == 1
            before = await redis.hgetall(key)
            await old.finish("success")
            assert await redis.hgetall(key) == before
            await permits[0].finish("success")
            await acquire(pair[1])

    asyncio.run(run())


@pytest.mark.parametrize("state", ["closed", "open", "half_open"])
def test_unavailable_redis_never_substitutes_local_state(redis_url, state):
    async def run():
        async with breakers(redis_url, circuit_failure_threshold=1) as (pair, redis, key):
            permit = await acquire(pair[0])
            if state != "closed":
                await permit.finish("failure")
            if state == "half_open":
                await redis.hset(key, "until", 1)
                permit = await acquire(pair[0])
            before = await redis.hgetall(key)
            unavailable = redis_client("redis://127.0.0.1:1/0", timeout=0.05)
            broken = CircuitBreaker(unavailable, settings())
            try:
                with pytest.raises(ProviderError) as error:
                    await acquire(broken)
                assert error.value.code == "circuit_store_unavailable"
                with pytest.raises(ProviderError) as error:
                    await broken.execute(key, "finish", permit.token, permit.epoch, "success")
                assert error.value.code == "circuit_store_unavailable"
                assert await redis.hgetall(key) == before
            finally:
                await unavailable.aclose()

    asyncio.run(run())


def test_rejected_admission_releases_recovery_probe_for_another_team(redis_url):
    async def run():
        calls = []
        config = settings(
            circuit_enabled=True,
            rate_limit_enabled=True,
            circuit_failure_threshold=1,
            circuit_namespace="test:circuit:" + uuid4().hex,
            rate_limit_namespace="test:limits:" + uuid4().hex,
            redis_url=redis_url,
        )
        config.teams["test"].limits = RateLimitPolicy(token_burst=1)
        config.teams["eligible"] = TeamPolicy(
            api_key_sha256=hashlib.sha256(b"eligible-team-key").hexdigest(),
            allowed_providers=["groq"],
        )

        def upstream(request):
            calls.append(request)
            return httpx.Response(200, json=completion())

        apps = [create_app(config, transport=httpx.MockTransport(upstream)) for _ in range(2)]

        async with (
            apps[0].router.lifespan_context(apps[0]),
            apps[1].router.lifespan_context(apps[1]),
        ):
            breaker = apps[0].state.circuit
            key = breaker.key("groq", str(config.groq_base_url), config.groq_model)
            try:
                permit = await breaker.acquire("groq", str(config.groq_base_url), config.groq_model)
                await permit.finish("failure")
                await apps[0].state.redis.hset(key, "until", 1)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=apps[0]), base_url="http://test"
                ) as client:
                    assert (
                        await client.post("/v1/chat/completions", json=BODY, headers=AUTH)
                    ).status_code == 413
                assert calls == []
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=apps[1]), base_url="http://test"
                ) as client:
                    assert (
                        await client.post(
                            "/v1/chat/completions",
                            json=BODY,
                            headers={"Authorization": "Bearer eligible-team-key"},
                        )
                    ).status_code == 200
                assert len(calls) == 1
            finally:
                await apps[0].state.redis.delete(key, apps[0].state.rate_limiter.key("eligible"))

    asyncio.run(run())
