import asyncio

import httpx

from scripts.load_gateway import expected_behavior, mock_app, percentile


def test_percentiles_include_tail_and_empty_case():
    assert percentile([], 0.99) is None
    assert percentile([1, 2, 3, 4, 100], 0.5) == 3
    assert percentile([1, 2, 3, 4, 100], 0.99) == 100


def test_expected_errors_are_not_silently_accepted_in_healthy_scenarios():
    report = [{"errors": {"rate_limiter_unavailable": 4}, "error_rate": 1}]
    assert not expected_behavior("normal", report)
    assert expected_behavior("redis-outage", report)
    assert not expected_behavior("redis-outage", [{"errors": {}, "error_rate": 0}])


def test_mock_failure_and_partial_stream_have_deterministic_counters():
    async def scenario():
        app = mock_app(latency=0, fail_every=3, interrupt_every=2)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://mock"
        ) as c:
            good = await c.post("/chat/completions", json={"stream": True})
            partial = await c.post("/chat/completions", json={"stream": True})
            failed = await c.post("/chat/completions", json={})
            assert "[DONE]" in good.text
            assert "[DONE]" not in partial.text
            assert failed.status_code == 503
            assert (await c.get("/stats")).json() == {"attempts": 3, "completed": 1}

    asyncio.run(scenario())
