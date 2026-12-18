"""Distributed admission limits; token charges are estimates, not billing records."""

import asyncio
import hashlib
import logging
import math
from importlib.resources import files

from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from llm_gateway.core.settings import RateLimitPolicy
from llm_gateway.observability.tracing import traced
from llm_gateway.providers.base import ProviderError
from llm_gateway.schemas.chat import ChatRequest

BUCKET_SCRIPT = files("llm_gateway.limits").joinpath("bucket.lua").read_text(encoding="utf-8")
logger = logging.getLogger(__name__)


def redis_client(url: str, timeout: float = 1, max_connections: int = 32) -> Redis:
    pool = BlockingConnectionPool.from_url(
        url,
        max_connections=max_connections,
        timeout=timeout,
        socket_timeout=timeout,
        socket_connect_timeout=timeout,
        retry=Retry(NoBackoff(), 0),
        decode_responses=True,
    )
    return Redis.from_pool(pool)


def estimated_tokens(request: ChatRequest) -> int:
    """Byte-based prompt allowance plus output cap; tokenizer/framing can differ."""
    return (
        8
        + sum(len(m.content.encode("utf-8")) + 16 for m in request.messages)
        + request.max_completion_tokens
    )


class RedisRateLimiter:
    def __init__(
        self, redis: Redis, namespace: str, *, max_in_flight: int = 32, wait_timeout: float = 1
    ):
        self.redis = redis
        self.namespace = namespace
        self.script = redis.register_script(BUCKET_SCRIPT)
        # Queue requests fairly before entering redis-py's connection pool.
        # Otherwise new arrivals can repeatedly overtake existing pool waiters.
        self.slots = asyncio.Semaphore(max_in_flight)
        self.wait_timeout = wait_timeout

    def key(self, team: str) -> str:
        return f"{self.namespace}:{hashlib.sha256(team.encode()).hexdigest()}"

    @traced("gateway.admission")
    async def acquire(self, team: str, policy: RateLimitPolicy, cost: int) -> dict[str, str]:
        if cost <= 0:
            raise ValueError("Token cost must be positive")
        if cost > policy.token_burst:
            raise ProviderError(
                413,
                "rate_limit_request_too_large",
                "Estimated tokens exceed the team's burst capacity. Reduce prompt or output limit.",
            )
        signature = hashlib.sha256(policy.model_dump_json().encode()).hexdigest()
        try:
            async with asyncio.timeout(self.wait_timeout):
                await self.slots.acquire()
            try:
                allowed, requests, tokens, retry_ms = await self.script(
                    keys=[self.key(team)],
                    args=[
                        signature,
                        policy.requests_per_minute,
                        policy.tokens_per_minute,
                        policy.request_burst,
                        policy.token_burst,
                        cost,
                    ],
                )
            finally:
                self.slots.release()
        except (RedisError, OSError, TimeoutError) as exc:
            reason = "queue_wait_timeout" if isinstance(exc, TimeoutError) else type(exc).__name__
            if str(exc) == "No connection available.":
                reason = "connection_pool_timeout"
            logger.warning("rate_limiter_unavailable error_type=%s", reason)
            raise ProviderError(
                503, "rate_limiter_unavailable", "Rate limiting is temporarily unavailable.", "1"
            ) from exc
        if allowed == -1:
            raise ProviderError(
                503,
                "rate_limit_policy_conflict",
                "Team rate policy differs across workers or from active Redis state.",
            )
        headers = {
            "X-RateLimit-Limit-Requests": str(policy.request_burst),
            "X-RateLimit-Limit-Tokens": str(policy.token_burst),
            "X-RateLimit-Remaining-Requests": str(requests),
            "X-RateLimit-Remaining-Tokens": str(tokens),
            "X-RateLimit-Requested-Tokens": str(cost),
        }
        if not allowed:
            raise ProviderError(
                429,
                "team_rate_limited",
                "Team rate limit reached.",
                str(max(1, math.ceil(retry_ms / 1000))),
                headers=headers,
            )
        return headers
