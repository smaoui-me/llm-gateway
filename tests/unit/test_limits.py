import asyncio

import pytest
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from llm_gateway.core.settings import RateLimitPolicy
from llm_gateway.limits.redis import RedisRateLimiter, estimated_tokens
from llm_gateway.providers.base import ProviderError
from llm_gateway.schemas.chat import ChatRequest


def test_estimate_includes_utf8_message_overhead_and_output_cap():
    request = ChatRequest(messages=[{"role": "user", "content": "🌍"}], max_completion_tokens=32)
    assert estimated_tokens(request) == 8 + 16 + 4 + 32


@pytest.mark.parametrize(
    "field,value",
    [
        ("requests_per_minute", 0),
        ("tokens_per_minute", -1),
        ("request_burst", True),
        ("token_burst", 0),
    ],
)
def test_invalid_policy_rejected(field, value):
    with pytest.raises(ValidationError):
        RateLimitPolicy(**{field: value})


def test_backend_errors_are_sanitized_and_fail_closed():
    class FailedRedis:
        def register_script(self, script):
            async def fail(**kwargs):
                raise RedisConnectionError("redis://secret@private-host")

            return fail

    async def run():
        with pytest.raises(ProviderError) as caught:
            await RedisRateLimiter(FailedRedis(), "test").acquire("team", RateLimitPolicy(), 1)
        assert caught.value.status == 503
        assert caught.value.retry_after == "1"
        assert "secret" not in str(caught.value)

    asyncio.run(run())


def test_oversized_requests_do_not_contact_redis():
    class UnusedRedis:
        def register_script(self, script):
            async def unexpected(**kwargs):
                pytest.fail("Oversized request contacted Redis")

            return unexpected

    async def run():
        with pytest.raises(ProviderError) as caught:
            await RedisRateLimiter(UnusedRedis(), "test").acquire(
                "team", RateLimitPolicy(token_burst=10), 11
            )
        assert caught.value.status == 413
        assert caught.value.retry_after is None

    asyncio.run(run())


@pytest.mark.parametrize("cancel_waiter", [True, False])
def test_cancelled_work_does_not_leak_admission_queue_slots(cancel_waiter):
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        class SlowRedis:
            def register_script(self, script):
                async def execute(**kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        started.set()
                        await release.wait()
                    return [1, 1, 1, 0]

                return execute

        limiter = RedisRateLimiter(SlowRedis(), "test", max_in_flight=1)
        first = asyncio.create_task(limiter.acquire("a", RateLimitPolicy(), 1))
        await started.wait()
        if cancel_waiter:
            waiting = asyncio.create_task(limiter.acquire("a", RateLimitPolicy(), 1))
            await asyncio.sleep(0)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            release.set()
            await first
        else:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        await asyncio.wait_for(limiter.acquire("a", RateLimitPolicy(), 1), 1)
        assert calls == 2

    asyncio.run(run())


def test_queue_timeout_fails_closed_without_executing_an_extra_script():
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        class SlowRedis:
            def register_script(self, script):
                async def execute(**kwargs):
                    nonlocal calls
                    calls += 1
                    started.set()
                    await release.wait()
                    return [1, 0, 0, 0]

                return execute

        limiter = RedisRateLimiter(SlowRedis(), "test", max_in_flight=1, wait_timeout=0.01)
        first = asyncio.create_task(limiter.acquire("a", RateLimitPolicy(), 1))
        await started.wait()
        with pytest.raises(ProviderError) as caught:
            await limiter.acquire("a", RateLimitPolicy(), 1)
        assert caught.value.status == 503
        release.set()
        await first
        assert calls == 1

    asyncio.run(run())
