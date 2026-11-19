import hashlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from llm_gateway.core.settings import Settings
from llm_gateway.main import create_app

KEY = "team-a-key"
AUTH = {"Authorization": f"Bearer {KEY}"}
POLICY = {
    "api_key_sha256": hashlib.sha256(KEY.encode()).hexdigest(),
    "allowed_providers": ["groq", "openrouter"],
}
BODY = {"messages": [{"role": "user", "content": "Hello"}]}


def app(handler, **overrides):
    settings = Settings(
        _env_file=None,
        **{
            "teams": {"a": POLICY},
            "groq_api_key": "groq-secret",
            "openrouter_api_key": "router-secret",
            "groq_model": "groq-model",
            "groq_base_url": "https://groq.test/v1",
            "openrouter_base_url": "https://router.test/v1",
            "openrouter_model": "openrouter/free",
            **overrides,
        },
    )
    return create_app(settings, transport=httpx.MockTransport(handler))


def success(request):
    return httpx.Response(
        200,
        json={
            "id": "test",
            "created": 1,
            "object": "chat.completion",
            "model": "actual/free-model",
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


def unexpected(request):
    pytest.fail("Request must not reach a provider")


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": f"Basic {KEY}"},
        {"Authorization": "Bearer groq-secret"},
    ],
)
def test_authentication_blocks_upstream(headers):
    with TestClient(app(unexpected)) as client:
        response = client.post("/v1/chat/completions", json=BODY, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_unconfigured_auth_fails_closed_but_health_stays_available():
    with TestClient(app(unexpected, teams={})) as client:
        assert client.post("/v1/chat/completions", json=BODY, headers=AUTH).status_code == 503
        assert client.get("/healthz").status_code == 200


@pytest.mark.parametrize("provider", ["groq", "openrouter"])
def test_explicit_provider_uses_correct_secret_url_and_model(provider):
    calls = []

    def upstream(request):
        calls.append(request)
        is_groq = provider == "groq"
        assert request.url.host == ("groq.test" if is_groq else "router.test")
        assert request.headers["authorization"] == (
            "Bearer groq-secret" if is_groq else "Bearer router-secret"
        )
        payload = json.loads(request.content)
        assert payload["model"] == ("groq-model" if is_groq else "openrouter/free")
        assert "provider" not in payload
        return success(request)

    with TestClient(app(upstream), headers=AUTH) as client:
        response = client.post("/v1/chat/completions", json={**BODY, "provider": provider})
    assert response.status_code == 200
    assert response.headers["x-gateway-provider"] == provider
    assert response.json()["model"] == "actual/free-model"
    assert len(calls) == 1


def test_default_provider_is_configurable():
    with TestClient(app(success, default_provider="openrouter"), headers=AUTH) as client:
        response = client.post("/v1/chat/completions", json=BODY)
    assert response.headers["x-gateway-provider"] == "openrouter"


@pytest.mark.parametrize("default", ["groq", "openrouter"])
def test_permissions_cover_explicit_and_default_routes(default):
    policy = {**POLICY, "allowed_providers": ["groq"]}
    with TestClient(
        app(unexpected, teams={"a": policy}, default_provider=default), headers=AUTH
    ) as client:
        body = BODY if default == "openrouter" else {**BODY, "provider": "openrouter"}
        response = client.post("/v1/chat/completions", json=body)
    assert response.status_code == 403


def test_second_team_has_independent_permissions():
    second_key = "second-team"
    teams = {
        "a": POLICY,
        "b": {
            "api_key_sha256": hashlib.sha256(second_key.encode()).hexdigest(),
            "allowed_providers": ["openrouter"],
        },
    }
    with TestClient(app(success, teams=teams)) as client:
        headers = {"Authorization": f"Bearer {second_key}"}
        assert client.post("/v1/chat/completions", json=BODY, headers=headers).status_code == 403
        assert (
            client.post(
                "/v1/chat/completions", json={**BODY, "provider": "openrouter"}, headers=headers
            ).status_code
            == 200
        )


@pytest.mark.parametrize(
    "body,status",
    [
        ({**BODY, "provider": "unknown"}, 422),
        ({**BODY, "provider": "openrouter", "model": "paid-model"}, 400),
    ],
)
def test_unsupported_routes_and_models(body, status):
    with TestClient(app(unexpected), headers=AUTH) as client:
        assert client.post("/v1/chat/completions", json=body).status_code == status


def test_missing_openrouter_key():
    with TestClient(app(unexpected, openrouter_api_key=""), headers=AUTH) as client:
        response = client.post("/v1/chat/completions", json={**BODY, "provider": "openrouter"})
    assert response.status_code == 503


@pytest.mark.parametrize("status,expected", [(401, 502), (429, 429), (503, 502)])
def test_openrouter_failure_does_not_silently_fall_back(status, expected):
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(status, text="router-secret", headers={"Retry-After": "5"})

    with TestClient(app(upstream), headers=AUTH) as client:
        response = client.post("/v1/chat/completions", json={**BODY, "provider": "openrouter"})
    assert response.status_code == expected
    assert "router-secret" not in response.text
    assert len(calls) == 1
    if status == 429:
        assert response.headers["retry-after"] == "5"


def test_duplicate_team_keys_rejected():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, teams={"a": POLICY, "b": POLICY})
