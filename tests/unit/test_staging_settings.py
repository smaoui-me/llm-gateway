import hashlib
import json

import pytest
from pydantic import ValidationError

from llm_gateway.core.settings import Settings, load_settings


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"auth_mode": "postgres", "database_url": "postgresql://test"},
        {"auth_mode": "postgres", "database_url": "postgresql://test", "docs_enabled": False},
    ],
)
def test_staging_rejects_unprotected_configuration(overrides):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="staging", **overrides)


def test_secret_files_load_staging_configuration(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GATEWAY_SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "staging")
    monkeypatch.setenv("GATEWAY_AUTH_MODE", "postgres")
    monkeypatch.setenv("GATEWAY_DOCS_ENABLED", "false")
    for name, value in {
        "GATEWAY_DATABASE_URL": "postgresql://runtime@postgres/gateway",
        "GATEWAY_OPERATOR_API_KEY_SHA256": hashlib.sha256(b"operator").hexdigest(),
        "GATEWAY_TEAMS": json.dumps({"a": {"allowed_providers": ["groq"]}}),
        "GROQ_API_KEY": "provider-secret",
    }.items():
        (tmp_path / name).write_text(value)
    settings = load_settings()
    assert settings.auth_mode == "postgres" and not settings.docs_enabled
    assert settings.teams["a"].api_key_sha256 is None
    assert settings.groq_api_key.get_secret_value() == "provider-secret"


def test_postgres_mode_rejects_static_key_configuration():
    with pytest.raises(ValidationError, match="static team key hashes"):
        Settings(
            _env_file=None,
            auth_mode="postgres",
            database_url="postgresql://test",
            teams={"a": {"allowed_providers": ["groq"], "api_key_sha256": "a" * 64}},
        )
