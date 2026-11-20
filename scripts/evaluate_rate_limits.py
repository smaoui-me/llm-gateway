"""Repeatable real-Redis evaluation with two gateway instances and a fake LLM.

No provider keys, prompts from .env, or paid API calls are used. Only this run's
unique Redis keys are removed. This is an in-process load evaluation, not a
network or production throughput benchmark.
"""

import argparse
import asyncio
import hashlib
import json
import math
import os
import platform
import statistics
import time
from collections import Counter
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
from redis.asyncio import Redis

from llm_gateway.core.settings import RateLimitPolicy, Settings
from llm_gateway.limits.redis import RedisRateLimiter, estimated_tokens
from llm_gateway.main import create_app
from llm_gateway.schemas.chat import ChatRequest


def latency_summary(values):
    ordered = sorted(values)

    def percentile(p):
        return round(ordered[min(len(ordered) - 1, math.ceil(len(ordered) * p) - 1)], 3)

    return {
        "p50_ms": percentile(0.5),
        "p95_ms": percentile(0.95),
        "p99_ms": percentile(0.99),
        "mean_ms": round(statistics.mean(values), 3),
    }


async def scenario(url, count, concurrency, dimension):
    namespace = f"eval:llm-gateway:{uuid4().hex}"
    body = {"messages": [{"role": "user", "content": "test"}], "max_completion_tokens": 16}
    cost = estimated_tokens(ChatRequest(**body))
    capacity = 25
    # Slow refill isolates the initial burst during a short run. Bounds below
    # still account for any refill that occurs while the evaluation executes.
    policy = RateLimitPolicy(
        requests_per_minute=1 if dimension == "requests" else 1_000_000,
        request_burst=capacity if dimension == "requests" else count,
        tokens_per_minute=1 if dimension == "tokens" else 1_000_000,
        token_burst=capacity * cost if dimension == "tokens" else count * cost,
    )
    calls = 0

    def upstream(request):
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "id": "eval",
                "created": 1,
                "object": "chat.completion",
                "model": "mock-model",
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
        groq_api_key="evaluation-only",
        groq_model="mock-model",
        rate_limit_enabled=True,
        redis_url=url,
        rate_limit_namespace=namespace,
        redis_timeout_seconds=10,
        teams={
            "eval": {
                "api_key_sha256": hashlib.sha256(b"evaluation-team").hexdigest(),
                "allowed_providers": ["groq"],
                "limits": policy,
            }
        },
    )
    inspector = Redis.from_url(url, decode_responses=True)
    key = RedisRateLimiter(inspector, namespace).key("eval")
    try:
        await inspector.ping()
        async with AsyncExitStack() as stack:
            clients = []
            for _ in range(2):
                app = create_app(settings, transport=httpx.MockTransport(upstream))
                await stack.enter_async_context(app.router.lifespan_context(app))
                clients.append(
                    await stack.enter_async_context(
                        httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=app),
                            base_url="http://eval",
                            headers={"Authorization": "Bearer evaluation-team"},
                        )
                    )
                )
            semaphore = asyncio.Semaphore(concurrency)

            async def request(index):
                async with semaphore:
                    start = time.perf_counter()
                    reply = await clients[index % 2].post("/v1/chat/completions", json=body)
                    duration = (time.perf_counter() - start) * 1000
                    valid_retry = (
                        reply.status_code != 429 or int(reply.headers.get("retry-after", "0")) > 0
                    )
                    error = (
                        reply.json().get("error", {}).get("code")
                        if reply.status_code >= 400
                        else None
                    )
                    return reply.status_code, duration, valid_retry, error

            start = time.perf_counter()
            results = await asyncio.gather(*(request(i) for i in range(count)))
            elapsed = time.perf_counter() - start
        accepted = sum(r[0] == 200 for r in results)
        rejected = sum(r[0] == 429 for r in results)
        cap, rate, charge = (
            (policy.request_burst, policy.requests_per_minute, 1)
            if dimension == "requests"
            else (policy.token_burst, policy.tokens_per_minute, cost)
        )
        upper_bound = math.floor((cap + elapsed * rate / 60) / charge)
        state = await inspector.hgetall(key)
        checks = {
            "no_overshoot": accepted <= upper_bound,
            "initial_capacity_available": accepted >= capacity,
            "only_expected_statuses": accepted + rejected == count,
            "denials_never_reached_provider": calls == accepted,
            "retry_after_on_all_denials": all(r[2] for r in results),
            "nonnegative_buckets": all(float(state[name]) >= 0 for name in ("requests", "tokens")),
        }
        return {
            "dimension": dimension,
            "requests": count,
            "concurrency": concurrency,
            "gateway_instances": 2,
            "accepted": accepted,
            "rejected": rejected,
            "provider_calls": calls,
            "status_counts": dict(Counter(str(r[0]) for r in results)),
            "error_codes": dict(Counter(r[3] for r in results if r[3])),
            "admission_upper_bound": upper_bound,
            "estimated_tokens_per_request": cost,
            "policy": policy.model_dump(),
            "duration_seconds": round(elapsed, 3),
            "latency": latency_summary([r[1] for r in results]),
            "checks": checks,
            "passed": all(checks.values()),
        }
    finally:
        await inspector.delete(key)
        await inspector.aclose()


async def main(args):
    url = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/0")
    results = [
        await scenario(url, args.requests, args.concurrency, dimension)
        for dimension in ("requests", "tokens")
    ]
    report = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "environment": {
            "python": platform.python_version(),
            "os": platform.system(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
        },
        "scope": "In-process ASGI gateways; real Redis; mocked LLM; no provider spending.",
        "latency_note": (
            "Includes local queueing, auth, Redis, and mock response; "
            "excludes semaphore wait. Not production overhead."
        ),
        "results": results,
        "passed": all(r["passed"] for r in results),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for result in results:
        print(
            f"{result['dimension']}: accepted={result['accepted']}, rejected={result['rejected']}, "
            f"p99={result['latency']['p99_ms']}ms, passed={result['passed']}"
        )
    print(f"Report: {args.output}")
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=5000, help="Requests per scenario")
    parser.add_argument("--concurrency", type=int, default=200)
    parser.add_argument("--output", type=Path, default=Path("artifacts/rate-limits.json"))
    args = parser.parse_args()
    if not 100 <= args.requests <= 100_000 or not 1 <= args.concurrency <= args.requests:
        parser.error("Use 100..100000 requests and 1..requests concurrency.")
    asyncio.run(main(args))
