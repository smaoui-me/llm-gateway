import asyncio
import hashlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from llm_gateway.core.settings import Settings
from llm_gateway.main import create_app

PAYLOAD = {"messages": [{"role": "user", "content": "Hello"}]}
SECRET = "test-secret-never-return"
TEAM_KEY = "test-team-key"
AUTH = {"Authorization": f"Bearer {TEAM_KEY}"}
TEAMS = {
    "test": {
        "api_key_sha256": hashlib.sha256(TEAM_KEY.encode()).hexdigest(),
        "allowed_providers": ["groq", "openrouter"],
    }
}


def authenticated_client(app):
    return TestClient(app, headers=AUTH)


def completion():
    return {
        "id": "chat-test",
        "object": "chat.completion",
        "created": 123,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Hello!"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        "x_groq": {"private": "metadata"},
    }


def make_app(handler, **overrides):
    settings = Settings(
        _env_file=None,
        teams=TEAMS,
        groq_api_key=overrides.pop("groq_api_key", SECRET),
        groq_model="test-model",
        groq_base_url="https://groq.test/openai/v1/",
        **overrides,
    )
    return create_app(settings, transport=httpx.MockTransport(handler))


def test_success_forwards_supported_fields_and_normalizes_response():
    calls = []

    def upstream(request):
        calls.append(request)
        assert str(request.url) == "https://groq.test/openai/v1/chat/completions"
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        body = json.loads(request.content)
        assert body["model"] == "test-model"
        assert body["messages"] == PAYLOAD["messages"]
        assert body["stream"] is False
        assert body["max_completion_tokens"] == 64
        assert body["temperature"] == 0.2
        assert request.extensions["timeout"]["read"] == 60
        return httpx.Response(200, json=completion())

    with authenticated_client(make_app(upstream)) as client:
        response = client.post(
            "/v1/chat/completions",
            json={
                **PAYLOAD,
                "model": "test-model",
                "max_completion_tokens": 64,
                "temperature": 0.2,
            },
        )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "Hello!"
    assert response.json()["usage"]["total_tokens"] == 5
    assert "x_groq" not in response.json()
    assert SECRET not in response.text
    assert len(calls) == 1


def test_default_model_and_generation_limit():
    def upstream(request):
        body = json.loads(request.content)
        assert body["model"] == "test-model"
        assert body["max_completion_tokens"] == 512
        assert "temperature" not in body
        return httpx.Response(200, json=completion())

    with authenticated_client(make_app(upstream)) as client:
        assert client.post("/v1/chat/completions", json=PAYLOAD).status_code == 200


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"messages": []},
        {"messages": [{"role": "tool", "content": "x"}]},
        {"messages": [{"role": "user", "content": ""}]},
        {**PAYLOAD, "stream": "yes"},
        {**PAYLOAD, "tools": []},
        {**PAYLOAD, "temperature": -1},
        {**PAYLOAD, "temperature": 3},
        {**PAYLOAD, "max_completion_tokens": 0},
        {**PAYLOAD, "max_completion_tokens": 8193},
        {**PAYLOAD, "max_completion_tokens": True},
        {**PAYLOAD, "model": ""},
        {"messages": [{"role": "user", "content": "x" * 100001}]},
        {"messages": PAYLOAD["messages"] * 101},
    ],
)
def test_invalid_input_never_calls_provider(payload):
    def unexpected(request):
        pytest.fail("Invalid request reached provider")

    with authenticated_client(make_app(unexpected)) as client:
        assert client.post("/v1/chat/completions", json=payload).status_code == 422


@pytest.mark.parametrize(
    "missing_key,model,status,code",
    [
        (True, None, 503, "provider_not_configured"),
        (False, "other-model", 400, "unsupported_model"),
    ],
)
def test_configuration_failures_do_not_call_provider(missing_key, model, status, code):
    def unexpected(request):
        pytest.fail("Unconfigured request reached provider")

    with authenticated_client(
        make_app(unexpected, groq_api_key="" if missing_key else SECRET)
    ) as client:
        response = client.post("/v1/chat/completions", json={**PAYLOAD, "model": model})
        assert client.get("/healthz").status_code == 200
    assert response.status_code == status
    assert response.json()["error"]["code"] == code


@pytest.mark.parametrize(
    "upstream_status,status,code",
    [
        (400, 400, "provider_rejected_request"),
        (404, 400, "provider_rejected_request"),
        (422, 400, "provider_rejected_request"),
        (401, 502, "provider_authentication_failed"),
        (403, 502, "provider_authentication_failed"),
        (429, 429, "provider_rate_limited"),
        (500, 502, "provider_error"),
        (503, 502, "provider_error"),
        (302, 502, "provider_error"),
    ],
)
def test_upstream_errors_are_sanitized_without_retries(upstream_status, status, code):
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(upstream_status, text=SECRET, headers={"Retry-After": "12"})

    with authenticated_client(make_app(upstream)) as client:
        response = client.post("/v1/chat/completions", json=PAYLOAD)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert SECRET not in response.text
    assert len(calls) == 1
    if upstream_status == 429:
        assert response.headers["retry-after"] == "12"
    else:
        assert "retry-after" not in response.headers


@pytest.mark.parametrize(
    "exception,status,code",
    [
        (httpx.ReadTimeout, 504, "provider_timeout"),
        (httpx.ConnectTimeout, 504, "provider_timeout"),
        (httpx.ConnectError, 502, "provider_unavailable"),
    ],
)
def test_network_errors(exception, status, code):
    def upstream(request):
        raise exception(SECRET, request=request)

    with authenticated_client(make_app(upstream)) as client:
        response = client.post("/v1/chat/completions", json=PAYLOAD)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert SECRET not in response.text


@pytest.mark.parametrize("body", ["not json", "{}", '{"choices": []}', "null"])
def test_malformed_provider_response(body):
    with authenticated_client(make_app(lambda request: httpx.Response(200, text=body))) as client:
        response = client.post("/v1/chat/completions", json=PAYLOAD)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "invalid_provider_response"


def test_concurrent_requests_and_client_cleanup():
    async def upstream(request):
        await asyncio.sleep(0.01)
        result = completion()
        result["choices"][0]["message"]["content"] = json.loads(request.content)["messages"][0][
            "content"
        ]
        return httpx.Response(200, json=result)

    app = make_app(upstream)

    async def run():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
            ) as client:
                responses = await asyncio.gather(
                    *[
                        client.post(
                            "/v1/chat/completions",
                            json={"messages": [{"role": "user", "content": str(index)}]},
                        )
                        for index in range(20)
                    ]
                )
                assert all(response.status_code == 200 for response in responses)
                assert [
                    response.json()["choices"][0]["message"]["content"] for response in responses
                ] == [str(index) for index in range(20)]
        assert app.state.groq.client.is_closed

    asyncio.run(run())


def test_settings_load_provider_variables_from_dotenv(tmp_path):
    env = tmp_path / ".env"
    env.write_text("GROQ_API_KEY=dotenv-secret\nGROQ_MODEL=dotenv-model\n", encoding="utf-8")
    settings = Settings(_env_file=env)
    assert settings.groq_api_key.get_secret_value() == "dotenv-secret"
    assert settings.groq_model == "dotenv-model"
    assert "dotenv-secret" not in repr(settings)
