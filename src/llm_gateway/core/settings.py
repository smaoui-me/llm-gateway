import os
import re
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict


class RateLimitPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    requests_per_minute: int = Field(default=60, ge=1, le=1_000_000, strict=True)
    tokens_per_minute: int = Field(default=10_000, ge=1, le=1_000_000_000, strict=True)
    request_burst: int = Field(default=60, ge=1, le=1_000_000, strict=True)
    token_burst: int = Field(default=10_000, ge=1, le=1_000_000_000, strict=True)


class BudgetPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    daily_tokens: int = Field(ge=1, le=1_000_000_000_000, strict=True)


class TeamPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    allowed_providers: list[Literal["groq", "openrouter"]] = Field(min_length=1)
    limits: RateLimitPolicy = Field(default_factory=RateLimitPolicy)
    budget: BudgetPolicy | None = None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GATEWAY_",
        env_file=".env",
        extra="ignore",
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    app_name: str = "LLM Gateway"
    environment: Literal["development", "test", "staging", "production"] = "development"
    auth_mode: Literal["static", "postgres"] = "static"
    docs_enabled: bool = True
    tracing_enabled: bool = False
    tracing_endpoint: HttpUrl | None = None
    tracing_service_name: str = Field(default="llm-gateway", min_length=1, max_length=100)
    tracing_sample_ratio: float = Field(default=0.1, ge=0, le=1)
    tracing_propagate_to_provider: bool = False
    operator_api_key_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    groq_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="GROQ_API_KEY")
    groq_base_url: HttpUrl = Field(
        default="https://api.groq.com/openai/v1", validation_alias="GROQ_BASE_URL"
    )
    groq_model: str = Field(
        default="openai/gpt-oss-20b", min_length=1, validation_alias="GROQ_MODEL"
    )
    provider_timeout_seconds: float = Field(default=60, gt=0, le=300)
    request_deadline_seconds: float = Field(default=90, gt=0, le=600)
    circuit_enabled: bool = False
    circuit_failure_threshold: int = Field(default=5, ge=1, le=100, strict=True)
    circuit_cooldown_seconds: float = Field(default=30, gt=0, le=600)
    circuit_namespace: str = Field(default="llm-gateway:circuits:v1", min_length=1)
    openrouter_api_key: SecretStr = Field(
        default=SecretStr(""), validation_alias="OPENROUTER_API_KEY"
    )
    openrouter_base_url: HttpUrl = Field(
        default="https://openrouter.ai/api/v1", validation_alias="OPENROUTER_BASE_URL"
    )
    openrouter_model: str = Field(
        default="openrouter/free", min_length=1, validation_alias="OPENROUTER_MODEL"
    )
    default_provider: Literal["groq", "openrouter"] = "groq"
    teams: dict[str, TeamPolicy] = Field(default_factory=dict)
    rate_limit_enabled: bool = False
    redis_url: SecretStr = SecretStr("redis://127.0.0.1:6379/0")
    redis_timeout_seconds: float = Field(default=1, gt=0, le=10)
    redis_max_connections: int = Field(default=32, ge=1, le=1000)
    rate_limit_namespace: str = Field(default="llm-gateway:limits:v1", min_length=1)
    database_url: SecretStr = SecretStr("")
    database_pool_size: int = Field(default=8, ge=1, le=64)
    database_timeout_seconds: float = Field(default=5, gt=0, le=30)

    @field_validator("circuit_failure_threshold", mode="before")
    @classmethod
    def parse_circuit_threshold(cls, value):
        # Environment and dotenv settings are strings. Normalize integer text
        # while retaining strict rejection of booleans and fractional values.
        if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value.strip()):
            return int(value)
        return value

    @model_validator(mode="after")
    def unique_team_keys(self):
        if self.tracing_enabled and self.tracing_endpoint is None:
            raise ValueError("Tracing requires an explicit OTLP HTTP traces endpoint.")
        hashes = [team.api_key_sha256 for team in self.teams.values() if team.api_key_sha256]
        if len(set(hashes)) != len(hashes):
            raise ValueError("Each team must have a unique API key hash.")
        if any(not name.strip() for name in self.teams):
            raise ValueError("Team names cannot be blank.")
        if self.auth_mode == "static" and any(
            not team.api_key_sha256 for team in self.teams.values()
        ):
            raise ValueError("Static authentication requires a key hash for every team.")
        if self.auth_mode == "postgres" and hashes:
            raise ValueError("PostgreSQL authentication does not accept static team key hashes.")
        if (
            any(team.budget for team in self.teams.values()) or self.auth_mode == "postgres"
        ) and not (self.database_url.get_secret_value()):
            raise ValueError(
                "GATEWAY_DATABASE_URL is required for budgets or PostgreSQL authentication."
            )
        if self.environment in {"staging", "production"}:
            if (
                self.auth_mode != "postgres"
                or self.docs_enabled
                or not self.operator_api_key_sha256
            ):
                raise ValueError(
                    "Staging/production requires PostgreSQL authentication, disabled docs, "
                    "and an operator API key hash."
                )
            for provider in ("groq", "openrouter"):
                url = getattr(self, f"{provider}_base_url")
                if (
                    url.scheme != "https"
                    or url.username
                    or url.password
                    or url.query
                    or url.fragment
                ):
                    raise ValueError(
                        "Staging/production provider URLs require HTTPS "
                        "without credentials, query or fragment."
                    )
        return self


def load_settings():
    """Compose secrets use the same names as environment variables."""
    directory = os.environ.get("GATEWAY_SECRETS_DIR")
    if directory:
        from pathlib import Path

        if not Path(directory).is_dir():
            raise ValueError("GATEWAY_SECRETS_DIR must identify an existing directory.")
    return Settings(_secrets_dir=directory)
