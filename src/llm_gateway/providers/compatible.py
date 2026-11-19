"""Shared single-attempt chat transport; upstream details never appear in client errors."""

import httpx
from pydantic import SecretStr, ValidationError

from llm_gateway.providers.base import ProviderError
from llm_gateway.schemas.chat import ChatRequest, ChatResponse


class CompatibleProvider:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        name: str,
        key: SecretStr,
        base_url: str,
        model: str,
        timeout: float,
    ):
        self.client = client
        self.name = name
        self.key = key
        self.base_url = base_url
        self.model = model
        self.timeout = timeout

    async def complete(self, request: ChatRequest) -> ChatResponse:
        key = self.key.get_secret_value().strip()
        if not key:
            raise ProviderError(
                503, "provider_not_configured", f"{self.name} API key is not configured."
            )
        if request.model is not None and request.model != self.model:
            raise ProviderError(400, "unsupported_model", "Only the configured model is supported.")
        payload = request.model_dump(exclude_none=True, exclude={"provider"})
        payload["model"] = self.model
        try:
            response = await self.client.post(
                f"{str(self.base_url).rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json=payload,
                timeout=self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(504, "provider_timeout", f"{self.name} request timed out.") from exc
        except httpx.RequestError as exc:
            raise ProviderError(
                502, "provider_unavailable", f"Could not reach {self.name}."
            ) from exc

        if response.status_code == 429:
            retry_after = response.headers.get("retry-after")
            raise ProviderError(
                429, "provider_rate_limited", f"{self.name} rate limit reached.", retry_after
            )
        if response.status_code in (401, 403):
            raise ProviderError(
                502, "provider_authentication_failed", f"{self.name} rejected gateway access."
            )
        if response.status_code in (400, 404, 422):
            raise ProviderError(
                400, "provider_rejected_request", f"{self.name} rejected the request or model."
            )
        if not response.is_success:
            raise ProviderError(502, "provider_error", f"{self.name} returned an upstream error.")
        try:
            return ChatResponse.model_validate(response.json())
        except (ValueError, ValidationError) as exc:
            raise ProviderError(
                502, "invalid_provider_response", f"{self.name} returned an invalid response."
            ) from exc
