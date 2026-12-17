import pytest
from pydantic import ValidationError

from llm_gateway.core.settings import Settings


def test_manual_circuit_environment_settings(monkeypatch):
    monkeypatch.setenv("GROQ_BASE_URL", "http://127.0.0.1:1/openai/v1")
    monkeypatch.setenv("GATEWAY_CIRCUIT_ENABLED", "true")
    monkeypatch.setenv("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("GATEWAY_CIRCUIT_COOLDOWN_SECONDS", "30")
    monkeypatch.setenv("GATEWAY_CIRCUIT_NAMESPACE", "manual-circuit-test")
    settings = Settings(_env_file=None)
    assert settings.circuit_enabled
    assert settings.circuit_failure_threshold == 2
    assert settings.circuit_cooldown_seconds == 30
    assert settings.circuit_namespace == "manual-circuit-test"
    assert str(settings.groq_base_url) == "http://127.0.0.1:1/openai/v1"


def test_threshold_from_dotenv(tmp_path, monkeypatch):
    monkeypatch.delenv("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("GATEWAY_CIRCUIT_FAILURE_THRESHOLD=2\n")
    assert Settings(_env_file=env_file).circuit_failure_threshold == 2


@pytest.mark.parametrize("value", ["0", "101", "-1", "2.5", "true", "", "two"])
def test_invalid_threshold_environment_rejected(monkeypatch, value):
    monkeypatch.setenv("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", value)
    with pytest.raises(ValidationError, match="circuit_failure_threshold"):
        Settings(_env_file=None)


@pytest.mark.parametrize("value", [True, False, 2.0, 2.5])
def test_threshold_remains_strict_for_programmatic_values(value):
    with pytest.raises(ValidationError, match="circuit_failure_threshold"):
        Settings(_env_file=None, circuit_failure_threshold=value)
