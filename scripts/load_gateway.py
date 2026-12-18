"""Finite, closed-loop HTTP load evaluation against disposable local infrastructure."""

import argparse
import asyncio
import hashlib
import json
import math
import multiprocessing
import os
import socket
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import psutil
import psycopg
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from psycopg import sql
from psycopg.conninfo import make_conninfo

SCENARIOS = (
    "normal",
    "ramp",
    "budget",
    "latency",
    "failures",
    "streaming",
    "redis-outage",
    "postgres-contention",
)
KEY = "local-load-test-only"


def mock_app(latency=0.01, fail_every=0, interrupt_every=0):
    """Synthetic, deterministic provider. Never mounted in the production application."""
    app = FastAPI()
    stats = {"attempts": 0, "completed": 0}

    @app.get("/stats")
    async def counters():
        return stats

    @app.post("/chat/completions")
    async def completion(request: Request):
        body = await request.json()
        stats["attempts"] += 1
        number = stats["attempts"]
        await asyncio.sleep(latency)
        if fail_every and number % fail_every == 0:
            return JSONResponse({"error": "synthetic failure"}, status_code=503)
        usage = {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}
        base = {"id": f"mock-{number}", "created": 1, "model": "mock-model"}
        if body.get("stream"):

            async def events():
                for content, finish in [("synthetic answer", None), (None, "stop")]:
                    chunk = {
                        **base,
                        "object": "chat.completion.chunk",
                        "choices": [
                            {"index": 0, "delta": {"content": content}, "finish_reason": finish}
                        ],
                    }
                    yield "data: " + json.dumps(chunk) + "\n\n"
                    await asyncio.sleep(latency)
                    if interrupt_every and number % interrupt_every == 0:
                        return
                yield (
                    "data: "
                    + json.dumps(
                        {**base, "object": "chat.completion.chunk", "choices": [], "usage": usage}
                    )
                    + "\n\n"
                )
                stats["completed"] += 1
                yield "data: [DONE]\n\n"

            return StreamingResponse(events(), media_type="text/event-stream")
        stats["completed"] += 1
        return {
            **base,
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "synthetic answer"},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        }

    return app


def serve(kind, port, config):
    # Child processes must never inherit real gateway/provider configuration.
    for key in list(os.environ):
        if key.startswith(("GATEWAY_", "GROQ_", "OPENROUTER_", "OTEL_")):
            del os.environ[key]
    if kind == "mock":
        app = mock_app(**config)
    else:
        from llm_gateway.core.settings import Settings
        from llm_gateway.main import create_app

        app = create_app(Settings(_env_file=None, **config))
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=port,
        log_level="critical",
        access_log=False,
        timeout_graceful_shutdown=15,
    )


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def server(kind, config):
    port = free_port()
    process = multiprocessing.get_context("spawn").Process(target=serve, args=(kind, port, config))
    process.start()
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                if not process.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError(f"{kind} server failed to start") from None
                time.sleep(0.05)
        yield f"http://127.0.0.1:{port}", process.pid
    finally:
        process.terminate()
        process.join(20)
        if process.is_alive():
            process.kill()
            process.join()


def percentile(values, fraction):
    """Nearest-rank percentile; retain all observations including failures."""
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)] if values else None


def expected_behavior(scenario, reports):
    allowed = {
        "budget": {"team_budget_exhausted"},
        "failures": {"provider_error"},
        "streaming": {"incomplete_stream"},
        "redis-outage": {"rate_limiter_unavailable"},
        "postgres-contention": {"budget_store_unavailable"},
    }.get(scenario, set())
    errors = {code for report in reports for code in report["errors"]}
    valid = errors <= allowed
    if scenario == "redis-outage":
        valid = valid and all(report["error_rate"] == 1 for report in reports)
    return valid


async def exercise(url, count, concurrency, stream):
    samples, errors, statuses = [], Counter(), Counter()
    first_content = []
    queue = asyncio.Queue()
    for _ in range(count):
        queue.put_nowait(None)
    started = time.perf_counter()
    async with httpx.AsyncClient(
        timeout=30,
        limits=httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency),
    ) as client:

        async def worker():
            while not queue.empty():
                queue.get_nowait()
                begin = time.perf_counter()
                code = None
                try:
                    async with client.stream(
                        "POST",
                        url + "/v1/chat/completions",
                        headers={"Authorization": f"Bearer {KEY}"},
                        json={
                            "messages": [{"role": "user", "content": "load"}],
                            "max_completion_tokens": 16,
                            "stream": stream,
                        },
                    ) as reply:
                        statuses[str(reply.status_code)] += 1
                        if reply.status_code != 200:
                            data = json.loads(await reply.aread())
                            code = data.get("error", {}).get("code", "http_error")
                        elif stream:
                            done, first = False, False
                            async for line in reply.aiter_lines():
                                if line == "data: [DONE]":
                                    done = True
                                elif line.startswith("data: "):
                                    event = json.loads(line[6:])
                                    if "error" in event:
                                        code = event["error"]["code"]
                                    if not first and any(
                                        c.get("delta", {}).get("content")
                                        for c in event.get("choices", [])
                                    ):
                                        first_content.append(time.perf_counter() - begin)
                                        first = True
                            if not done:
                                code = code or "missing_done"
                        else:
                            json.loads(await reply.aread())
                except (httpx.HTTPError, ValueError) as exc:
                    code = type(exc).__name__
                samples.append(time.perf_counter() - begin)
                if code:
                    errors[code] += 1

        await asyncio.gather(*(worker() for _ in range(concurrency)))
    elapsed = time.perf_counter() - started
    return {
        "requests": len(samples),
        "concurrency": concurrency,
        "elapsed_seconds": elapsed,
        "completed_rps": len(samples) / elapsed,
        "latency_seconds": {f"p{p}": percentile(samples, p / 100) for p in (50, 95, 99)},
        "first_content_p95_seconds": percentile(first_content, 0.95),
        "error_rate": sum(errors.values()) / len(samples),
        "errors": dict(errors),
        "http_statuses": dict(statuses),
    }


def ledger(url, team):
    with psycopg.connect(url) as conn:
        account = conn.execute(
            "SELECT COALESCE(sum(reserved_tokens),0), "
            "COALESCE(sum(consumed_tokens),0) FROM gateway_budget_accounts WHERE team=%s",
            (team,),
        ).fetchone()
        rows = conn.execute(
            "SELECT state, estimated_tokens, actual_tokens "
            "FROM gateway_budget_reservations WHERE team=%s",
            (team,),
        ).fetchall()
    held = sum(estimate for state, estimate, actual in rows if state != "settled")
    consumed = sum(actual for state, estimate, actual in rows if state == "settled")
    return {
        "reserved": account[0],
        "consumed": account[1],
        "reservations": len(rows),
        "states": dict(Counter(row[0] for row in rows)),
        "ledger_consistent": account == (held, consumed),
    }


def hold_account(url, team, ready, seconds):
    with psycopg.connect(url) as conn:
        conn.execute("SELECT 1 FROM gateway_budget_accounts WHERE team=%s FOR UPDATE", (team,))
        ready.set()
        time.sleep(seconds)


def run_scenario(args, url, scenario):
    team = "load-" + scenario
    limit = 100 if scenario == "budget" else 10_000_000
    with psycopg.connect(url) as conn:
        conn.execute(
            "INSERT INTO gateway_budget_accounts(team, period_start, token_limit) "
            "VALUES (%s, (clock_timestamp() AT TIME ZONE 'UTC')::date, %s)",
            (team, limit),
        )
    fault = {
        "latency": args.latency if scenario == "latency" else 0.001,
        "fail_every": args.fail_every if scenario == "failures" else 0,
        "interrupt_every": args.interrupt_every if scenario == "streaming" else 0,
    }
    with server("mock", fault) as (provider_url, provider_pid):
        config = {
            "groq_base_url": provider_url,
            "groq_api_key": "synthetic",
            "groq_model": "mock-model",
            "database_url": url,
            "rate_limit_enabled": True,
            "redis_url": args.redis_url,
            "rate_limit_namespace": "load:" + uuid4().hex,
            "redis_timeout_seconds": 0.2,
            "database_timeout_seconds": 10,
            "teams": {
                team: {
                    "api_key_sha256": hashlib.sha256(KEY.encode()).hexdigest(),
                    "allowed_providers": ["groq"],
                    "budget": {"daily_tokens": limit},
                    "limits": {
                        "requests_per_minute": 1000000,
                        "request_burst": 1000000,
                        "tokens_per_minute": 1000000000,
                        "token_burst": 1000000000,
                    },
                }
            },
        }
        if scenario == "redis-outage":
            # An explicitly unreachable local endpoint; never stop a shared Redis server.
            config["redis_url"] = "redis://127.0.0.1:1/0"
        with server("gateway", config) as (gateway_url, gateway_pid):
            processes = {
                "gateway": psutil.Process(gateway_pid),
                "mock": psutil.Process(provider_pid),
            }
            cpu_start = {key: sum(p.cpu_times()[:2]) for key, p in processes.items()}
            peak = {key: 0 for key in processes}
            stop = threading.Event()

            def sample():
                while not stop.is_set():
                    for key, process in processes.items():
                        peak[key] = max(peak[key], process.memory_info().rss)
                    stop.wait(0.05)

            sampler = threading.Thread(target=sample)
            sampler.start()
            lock = None
            try:
                if scenario == "postgres-contention":
                    ready = threading.Event()
                    lock = threading.Thread(
                        target=hold_account, args=(url, team, ready, args.lock_seconds)
                    )
                    lock.start()
                    if not ready.wait(5):
                        raise RuntimeError("Contention lock was not acquired")
                stages = (
                    [1, args.concurrency, args.concurrency * 2]
                    if scenario == "ramp"
                    else [args.concurrency]
                )
                reports = [
                    asyncio.run(exercise(gateway_url, args.requests, c, scenario == "streaming"))
                    for c in stages
                ]
            finally:
                stop.set()
                sampler.join()
                if lock:
                    lock.join()
            # Response delivery precedes final cleanup: wait for durable terminal states.
            deadline = time.monotonic() + 15
            while True:
                budget = ledger(url, team)
                if not any(budget["states"].get(s) for s in ("reserved", "dispatched")):
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("Budget cleanup did not complete")
                time.sleep(0.05)
            stats = httpx.get(provider_url + "/stats").json()
            budget["within_limit"] = budget["reserved"] + budget["consumed"] <= limit
            budget["confirmed_usage_matches"] = budget["consumed"] == stats["completed"] * 5
            budget["one_attempt_per_reservation"] = stats["attempts"] == budget["reservations"]
            resource = {
                key: {
                    "peak_rss_bytes": peak[key],
                    "cpu_seconds": sum(p.cpu_times()[:2]) - cpu_start[key],
                }
                for key, p in processes.items()
            }
    return {
        "scenario": scenario,
        "mock": fault,
        "stages": reports,
        "budget": budget,
        "provider": stats,
        "resources": resource,
        "expected_behavior": expected_behavior(scenario, reports),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=(*SCENARIOS, "all"), default="normal")
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--latency", type=float, default=0.2)
    parser.add_argument("--fail-every", type=int, default=3)
    parser.add_argument("--interrupt-every", type=int, default=4)
    parser.add_argument("--lock-seconds", type=float, default=2.5)
    parser.add_argument("--output", type=Path, default=Path("artifacts/load.json"))
    args = parser.parse_args()
    args.redis_url = os.environ.get("TEST_REDIS_URL")
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url or not args.redis_url:
        parser.error(
            "Set TEST_DATABASE_URL (CREATEDB role) and TEST_REDIS_URL to isolated services"
        )
    if min(args.requests, args.concurrency, args.fail_every, args.interrupt_every) < 1:
        parser.error("Counts must be positive")
    if not 0 <= args.latency <= 10 or not 0 <= args.lock_seconds <= 10:
        parser.error("Latency and lock durations must be between 0 and 10 seconds")
    name = "gateway_load_" + uuid4().hex
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
    url = make_conninfo(admin_url, dbname=name)
    try:
        from llm_gateway.budgets.migrations import migrate

        migrate(url)
        results = []
        for scenario in SCENARIOS if args.scenario == "all" else [args.scenario]:
            result = run_scenario(args, url, scenario)
            results.append(result)
            print(json.dumps(result, default=int), flush=True)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(
                {"model": "closed-loop; local synthetic provider", "results": results},
                indent=2,
                default=int,
            ),
            encoding="utf-8",
        )
        checks = (
            "ledger_consistent",
            "within_limit",
            "confirmed_usage_matches",
            "one_attempt_per_reservation",
        )
        if any(not result["budget"][key] for result in results for key in checks):
            raise SystemExit("Budget correctness check failed; inspect report")
        if any(not result["expected_behavior"] for result in results):
            raise SystemExit("Unexpected scenario errors; inspect report")
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


if __name__ == "__main__":
    main()
