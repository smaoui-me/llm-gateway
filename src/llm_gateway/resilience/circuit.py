"""Optional Redis circuit breaker. No local substitute and no provider retries."""

import hashlib
import math
from dataclasses import dataclass
from importlib.resources import files
from uuid import uuid4

from redis.exceptions import RedisError

from llm_gateway.observability.tracing import traced
from llm_gateway.providers.base import ProviderError

SCRIPT = files("llm_gateway.resilience").joinpath("circuit.lua").read_text(encoding="utf-8")
FAILURES = frozenset(
    {
        "provider_timeout",
        "request_deadline_exceeded",
        "provider_unavailable",
        "provider_error",
        "invalid_provider_response",
        "provider_stream_error",
        "incomplete_stream",
    }
)


@dataclass
class Permit:
    breaker: "CircuitBreaker"
    key: str
    token: str
    epoch: int
    generation: str

    async def finish(self, outcome):
        await self.breaker.execute(
            self.key, "finish", self.token, self.epoch, outcome, self.generation
        )


class CircuitBreaker:
    def __init__(self, redis, settings):
        self.redis = redis
        self.namespace = settings.circuit_namespace
        self.threshold = settings.circuit_failure_threshold
        self.cooldown = math.ceil(settings.circuit_cooldown_seconds * 1000)
        self.lease = math.ceil((settings.request_deadline_seconds + 30) * 1000)
        self.signature = f"v2:{self.threshold}:{self.cooldown}:{self.lease}"
        self.script = redis.register_script(SCRIPT)

    def key(self, provider, endpoint, model):
        digest = hashlib.sha256(f"{provider}|{endpoint}|{model}".encode()).hexdigest()
        return f"{self.namespace}:{digest}"

    async def execute(self, key, op, token, epoch=0, outcome="neutral", generation=""):
        try:
            result = await self.script(
                keys=[key],
                args=[
                    op,
                    self.signature,
                    self.threshold,
                    self.cooldown,
                    self.lease,
                    token,
                    epoch,
                    outcome,
                    generation,
                ],
            )
        except (RedisError, OSError) as exc:
            raise ProviderError(
                503, "circuit_store_unavailable", "Provider health checks are unavailable."
            ) from exc
        if result[0] == -1:
            raise ProviderError(
                503, "circuit_policy_conflict", "Circuit settings differ across active workers."
            )
        return result

    @traced("gateway.circuit.admission")
    async def acquire(self, provider, endpoint, model):
        key = self.key(provider, endpoint, model)
        token = uuid4().hex
        result = await self.execute(key, "acquire", token)
        allowed, value = result[:2]
        if not allowed:
            raise ProviderError(
                503,
                "provider_circuit_open",
                "Selected provider is temporarily unavailable; no alternate provider was called.",
                str(max(1, math.ceil(value / 1000))),
            )
        return Permit(self, key, token, value, result[2])
