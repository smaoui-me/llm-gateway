"""Real PostgreSQL, two gateway applications, explicitly mocked provider responses.

Requires TEST_DATABASE_URL. Uses unique teams, removes only its own rows, and
never reads provider keys. This evaluates accounting, not production throughput.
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
import psycopg

from llm_gateway.budgets.migrations import migrate
from llm_gateway.core.settings import Settings
from llm_gateway.limits.redis import estimated_tokens
from llm_gateway.main import create_app
from llm_gateway.providers.stream import encode_event
from llm_gateway.schemas.chat import ChatRequest


async def scenario(url, count, concurrency, mode):
    team = "eval-budget-" + uuid4().hex
    body = {"messages": [{"role": "user", "content": "test"}], "max_completion_tokens": 16}
    charge = estimated_tokens(ChatRequest(**body))
    limit = charge * 25
    calls = 0
    actual = 5 if mode == "refund" else charge

    def upstream(request):
        nonlocal calls
        calls += 1
        if mode == "unknown":
            chunk = {
                "id": "eval",
                "created": 1,
                "model": "mock-model",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"content": "OK"}, "finish_reason": "stop"}],
            }
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=encode_event(chunk) + b"data: [DONE]\n\n",
            )
        return httpx.Response(
            200,
            json={
                "id": "eval",
                "created": 1,
                "model": "mock-model",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 2,
                    "completion_tokens": actual - 2,
                    "total_tokens": actual,
                },
            },
        )

    settings = Settings(
        _env_file=None,
        database_url=url,
        database_timeout_seconds=15,
        groq_api_key="evaluation-only",
        groq_model="mock-model",
        rate_limit_enabled=False,
        teams={
            team: {
                "api_key_sha256": hashlib.sha256(b"budget-evaluation").hexdigest(),
                "allowed_providers": ["groq"],
                "budget": {"daily_tokens": limit},
            }
        },
    )
    try:
        async with AsyncExitStack() as stack:
            clients = []
            for _ in range(2):
                app = create_app(settings, transport=httpx.MockTransport(upstream))
                await stack.enter_async_context(app.router.lifespan_context(app))
                clients.append(
                    await stack.enter_async_context(
                        httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=app),
                            base_url="http://evaluation",
                            headers={"Authorization": "Bearer budget-evaluation"},
                        )
                    )
                )
            slots = asyncio.Semaphore(concurrency)

            async def request(index):
                async with slots:
                    started = time.perf_counter()
                    reply = await clients[index % 2].post(
                        "/v1/chat/completions", json={**body, "stream": mode == "unknown"}
                    )
                    code = (
                        reply.json().get("error", {}).get("code")
                        if reply.status_code >= 400
                        else None
                    )
                    # A 200 stream may still contain an application error.
                    stream_error = False
                    if mode == "unknown" and reply.status_code == 200:
                        frames = [
                            json.loads(line[6:])
                            for line in reply.text.splitlines()
                            if line.startswith("data: ") and line != "data: [DONE]"
                        ]
                        stream_error = any(
                            "error" in frame for frame in frames
                        ) or not reply.text.endswith("data: [DONE]\n\n")
                    return (
                        reply.status_code,
                        (time.perf_counter() - started) * 1000,
                        code,
                        stream_error,
                    )

            started = time.perf_counter()
            results = await asyncio.gather(*(request(i) for i in range(count)))
            duration = time.perf_counter() - started
            snapshot = await app.state.budget_store.summary(team, limit)
        accepted = sum(row[0] == 200 for row in results)
        denied = sum(row[0] == 429 and row[2] == "team_budget_exhausted" for row in results)
        with psycopg.connect(url) as conn:
            reservations, settled, uncertain = conn.execute(
                "SELECT count(*), count(*) FILTER (WHERE state='settled'), "
                "count(*) FILTER (WHERE state='uncertain') "
                "FROM gateway_budget_reservations WHERE team=%s",
                (team,),
            ).fetchone()
        checks = {
            "only_expected_responses": accepted + denied == count
            and not any(r[3] for r in results),
            "no_provider_calls_after_denial": calls == accepted == reservations,
            "no_oversubscription": snapshot["reserved_tokens"] + snapshot["consumed_tokens"]
            <= limit,
            "correct_held_tokens": snapshot["reserved_tokens"]
            == (accepted * charge if mode == "unknown" else 0),
            "correct_consumed_tokens": snapshot["consumed_tokens"]
            == (0 if mode == "unknown" else accepted * actual),
            "all_reservations_finalized": (uncertain if mode == "unknown" else settled) == accepted,
            "initial_capacity_used": accepted >= 25,
            "expected_admission_bound": accepted == 25
            if mode != "refund"
            else accepted <= limit // actual,
        }
        latencies = sorted(r[1] for r in results)
        return {
            "scenario": mode,
            "requests": count,
            "concurrency": concurrency,
            "accepted": accepted,
            "denied": denied,
            "provider_calls": calls,
            "status_counts": dict(Counter(str(r[0]) for r in results)),
            "error_codes": dict(Counter(r[2] for r in results if r[2])),
            "daily_budget": limit,
            "estimate_per_request": charge,
            "consumed_tokens": snapshot["consumed_tokens"],
            "reserved_tokens": snapshot["reserved_tokens"],
            "duration_seconds": round(duration, 3),
            "latency_ms": {
                **{
                    f"p{int(p * 100)}": round(latencies[math.ceil(len(latencies) * p) - 1], 3)
                    for p in (0.50, 0.95, 0.99)
                },
                "mean": round(statistics.mean(latencies), 3),
            },
            "checks": checks,
            "passed": all(checks.values()),
        }
    finally:
        with psycopg.connect(url) as conn:
            conn.execute(
                "DELETE FROM gateway_budget_audit WHERE reservation_id IN "
                "(SELECT id FROM gateway_budget_reservations WHERE team=%s)",
                (team,),
            )
            conn.execute("DELETE FROM gateway_budget_reservations WHERE team=%s", (team,))
            conn.execute("DELETE FROM gateway_budget_accounts WHERE team=%s", (team,))


async def evaluate(args, url):
    results = []
    for mode in ("exact", "refund", "unknown"):
        result = await scenario(url, args.requests, args.concurrency, mode)
        results.append(result)
        print(
            f"{mode}: accepted={result['accepted']}, denied={result['denied']}, "
            f"passed={result['passed']}",
            flush=True,
        )
    report = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "environment": {
            "python": platform.python_version(),
            "os": platform.system(),
            "cpu_count": os.cpu_count(),
        },
        "scope": (
            "Two in-process ASGI applications; real PostgreSQL; mocked LLM; "
            "rate limiter disabled to isolate budgets."
        ),
        "pool_size_per_application": 8,
        "database_timeout_seconds": 15,
        "latency_scope": (
            "Includes admission queue, database and mock response; "
            "excludes load-generator semaphore wait."
        ),
        "results": results,
        "passed": all(r["passed"] for r in results),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Report: {args.output}")
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=1000, help="Requests per scenario")
    parser.add_argument("--concurrency", type=int, default=100)
    parser.add_argument("--output", type=Path, default=Path("artifacts/budgets.json"))
    args = parser.parse_args()
    if not 100 <= args.requests <= 100_000 or not 1 <= args.concurrency <= args.requests:
        parser.error("Use 100..100000 requests and 1..requests concurrency.")
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        parser.error("Set TEST_DATABASE_URL to an explicit evaluation database.")
    migrate(url)
    asyncio.run(evaluate(args, url))
