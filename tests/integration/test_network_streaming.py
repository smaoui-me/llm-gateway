"""Real ASGI server shutdown/disconnect, with durable accounting and no paid calls."""

import asyncio
import socket

import httpx
import pytest
import uvicorn
from test_budget_api import AUTH, BODY, application
from test_streaming import chunk, event, response


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["disconnect", "shutdown"])
def test_network_interruption_closes_upstream_and_holds_unknown_usage(
    database_url, budget_team, mode
):
    async def scenario():
        closed = asyncio.Event()
        calls = []

        class SlowStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield event(chunk("partial"))
                await asyncio.sleep(60)

            async def aclose(self):
                await asyncio.sleep(0)
                closed.set()

        def upstream(request):
            calls.append(request)
            return response(SlowStream())

        app = application(database_url, budget_team, upstream)
        server = uvicorn.Server(
            uvicorn.Config(
                app, log_level="critical", access_log=False, timeout_graceful_shutdown=0.05
            )
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        if task.done():
                            await task
                        await asyncio.sleep(0.01)
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
                    async with client.stream(
                        "POST", "/v1/chat/completions", headers=AUTH, json={**BODY, "stream": True}
                    ) as reply:
                        rid = reply.headers["x-budget-reservation-id"]
                        async for line in reply.aiter_lines():
                            if line.startswith("data:"):
                                break
                        if mode == "shutdown":
                            server.should_exit = True
                            await asyncio.wait_for(task, 15)
                    await asyncio.wait_for(closed.wait(), 5)
                    if mode == "disconnect":
                        server.should_exit = True
                        await asyncio.wait_for(task, 15)
                # Server shutdown closes its pool; use a fresh connection to inspect durability.
                import psycopg

                with psycopg.connect(database_url) as conn:
                    row = conn.execute(
                        "SELECT state, actual_tokens FROM gateway_budget_reservations WHERE id=%s",
                        (rid,),
                    ).fetchone()
                assert row == ("uncertain", None)
                assert len(calls) == 1
            finally:
                server.should_exit = True
                if not task.done():
                    await asyncio.wait_for(task, 15)

    asyncio.run(scenario())
