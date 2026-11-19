from pydantic import Field, HttpUrl, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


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
