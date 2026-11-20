import hashlib

import httpx
import pytest
from fastapi.testclient import TestClient

from llm_gateway.core.settings import Settings
from llm_gateway.main import create_app
from llm_gateway.providers.base import ProviderError

KEY = "limit-test-key"
BODY = {"messages": [{"role": "user", "content": "Hi"}]}


def application():
    def no_provider(request):
        pytest.fail("Blocked request reached the provider")

    return create_app(
        Settings(
            _env_file=None,
            groq_api_key="fake",
            openrouter_api_key="fake",
            teams={
                "a": {
                    "api_key_sha256": hashlib.sha256(KEY.encode()).hexdigest(),
                    "allowed_providers": ["groq"],
                }
            },
        ),
        transport=httpx.MockTransport(no_provider),
    )


@pytest.mark.parametrize(
    "payload,key,status",
    [
        (BODY, "invalid", 401),
        ({**BODY, "provider": "openrouter"}, KEY, 403),
        ({**BODY, "model": "unknown"}, KEY, 400),
        ({"messages": []}, KEY, 422),
    ],
)
def test_validation_and_permissions_happen_before_consuming_quota(payload, key, status):
    class UnexpectedLimiter:
        async def acquire(self, *args):
            pytest.fail("Invalid request consumed quota")

    app = application()
    with TestClient(app) as client:
        app.state.rate_limiter = UnexpectedLimiter()
        result = client.post(
            "/v1/chat/completions", json=payload, headers={"Authorization": f"Bearer {key}"}
        )
    assert result.status_code == status


@pytest.mark.parametrize("stream", [False, True])
def test_backend_failure_blocks_chat_but_keeps_liveness(stream):
    class FailedLimiter:
        async def acquire(self, *args):
            raise ProviderError(503, "rate_limiter_unavailable", "Rate limiting unavailable.", "1")

    app = application()
    with TestClient(app, headers={"Authorization": f"Bearer {KEY}"}) as client:
        app.state.rate_limiter = FailedLimiter()
        result = client.post("/v1/chat/completions", json={**BODY, "stream": stream})
        assert client.get("/healthz").status_code == 200
    assert result.status_code == 503
    assert result.headers["retry-after"] == "1"
    assert result.headers["content-type"] == "application/json"
