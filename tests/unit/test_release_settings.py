import pytest
from pydantic import ValidationError

from llm_gateway.core.settings import Settings, load_settings


@pytest.mark.parametrize("environment", ["prod", "Production", "stagin", ""])
def test_unknown_environment_cannot_bypass_protection(environment):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment=environment)


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.test",
        "https://user:secret@example.test",
        "https://api.example.test?token=secret",
    ],
)
def test_protected_environment_rejects_unsafe_provider_url(url):
    with pytest.raises(ValidationError) as error:
        Settings(
            _env_file=None,
            environment="production",
            auth_mode="postgres",
            database_url="postgresql://test",
            docs_enabled=False,
            operator_api_key_sha256="a" * 64,
            groq_base_url=url,
        )
    assert "secret" not in str(error.value)


def test_validation_message_does_not_dump_input_secrets():
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, environment="production", groq_api_key="private-test-key")
    assert "private-test-key" not in str(error.value)


def test_missing_explicit_secrets_directory_is_an_error(monkeypatch, tmp_path):
    monkeypatch.setenv("GATEWAY_SECRETS_DIR", str(tmp_path / "missing"))
    with pytest.raises(ValueError, match="existing directory"):
        load_settings()
