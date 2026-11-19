from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class TeamPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    allowed_providers: list[Literal["groq", "openrouter"]] = Field(min_length=1)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GATEWAY_", env_file=".env", extra="ignore", populate_by_name=True
    )

    app_name: str = "LLM Gateway"
    environment: str = "development"
    groq_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="GROQ_API_KEY")
    groq_base_url: HttpUrl = Field(
        default="https://api.groq.com/openai/v1", validation_alias="GROQ_BASE_URL"
    )
    groq_model: str = Field(
        default="openai/gpt-oss-20b", min_length=1, validation_alias="GROQ_MODEL"
    )
    provider_timeout_seconds: float = Field(default=60, gt=0, le=300)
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

    @model_validator(mode="after")
    def unique_team_keys(self):
        hashes = [team.api_key_sha256 for team in self.teams.values()]
        if len(set(hashes)) != len(hashes):
            raise ValueError("Each team must have a unique API key hash.")
        if any(not name.strip() for name in self.teams):
            raise ValueError("Team names cannot be blank.")
        return self
