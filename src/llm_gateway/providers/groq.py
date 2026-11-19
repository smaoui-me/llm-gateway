"""Single-attempt Groq adapter; upstream details never appear in client errors."""

import httpx
from pydantic import ValidationError

from llm_gateway.core.settings import Settings
from llm_gateway.schemas.chat import ChatRequest, ChatResponse


class ProviderError(Exception):
    def __init__(self, status: int, code: str, message: str, retry_after: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after


class GroqProvider:
    def __init__(self, client: httpx.AsyncClient, settings: Settings):
        self.client = client
        self.settings = settings

    async def complete(self, request: ChatRequest) -> ChatResponse:
        key = self.settings.groq_api_key.get_secret_value().strip()
        if not key:
            raise ProviderError(503, "provider_not_configured", "Groq API key is not configured.")
        if request.model is not None and request.model != self.settings.groq_model:
            raise ProviderError(400, "unsupported_model", "Only the configured model is supported.")
        payload = request.model_dump(exclude_none=True)
        payload["model"] = self.settings.groq_model
        try:
            response = await self.client.post(
                f"{str(self.settings.groq_base_url).rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json=payload,
                timeout=self.settings.provider_timeout_seconds,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(504, "provider_timeout", "Groq request timed out.") from exc
        except httpx.RequestError as exc:
            raise ProviderError(502, "provider_unavailable", "Could not reach Groq.") from exc

        if response.status_code == 429:
            retry_after = response.headers.get("retry-after")
            raise ProviderError(
                429, "provider_rate_limited", "Groq rate limit reached.", retry_after
            )
        if response.status_code in (401, 403):
            raise ProviderError(
                502, "provider_authentication_failed", "Groq rejected gateway access."
            )
        if response.status_code in (400, 404, 422):
            raise ProviderError(
                400, "provider_rejected_request", "Groq rejected the request or model."
            )
        if not response.is_success:
            raise ProviderError(502, "provider_error", "Groq returned an upstream error.")
        try:
            return ChatResponse.model_validate(response.json())
        except (ValueError, ValidationError) as exc:
            raise ProviderError(
                502, "invalid_provider_response", "Groq returned an invalid response."
            ) from exc
