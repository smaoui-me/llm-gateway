"""Shared single-attempt chat transport; upstream details never appear in client errors."""

from email.utils import format_datetime, parsedate_to_datetime

import anyio
import httpx
from pydantic import SecretStr, ValidationError

from llm_gateway.observability.requests import current
from llm_gateway.observability.tracing import provider_headers, traced
from llm_gateway.providers.base import ProviderError
from llm_gateway.providers.stream import ProviderStream
from llm_gateway.resilience.circuit import FAILURES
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

    def prepare(self, request: ChatRequest) -> tuple[str, dict]:
        key = self.key.get_secret_value().strip()
        if not key:
            raise ProviderError(
                503, "provider_not_configured", f"{self.name} API key is not configured."
            )
        if request.model is not None and request.model != self.model:
            raise ProviderError(400, "unsupported_model", "Only the configured model is supported.")
        payload = request.model_dump(exclude_none=True, exclude={"provider"})
        payload["model"] = self.model
        if request.stream:
            payload["stream_options"] = {"include_usage": True}
        return key, payload

    def validate(self, request: ChatRequest) -> None:
        self.prepare(request)

    @traced("gateway.provider.complete")
    async def complete(self, request: ChatRequest) -> ChatResponse:
        context = current.get()
        try:
            with anyio.fail_after(context.remaining() if context else None):
                result = await self._complete(request)
        except TimeoutError as exc:
            if context:
                context.provider_outcome = "failure"
            raise ProviderError(
                504,
                "request_deadline_exceeded",
                "Generation deadline exceeded; usage may be unknown.",
            ) from exc
        except ProviderError as exc:
            if context:
                context.provider_outcome = "failure" if exc.code in FAILURES else "neutral"
            raise
        if context:
            context.provider_outcome = "success"
            context.usage = result.usage.total_tokens if result.usage else None
        return result

    async def _complete(self, request: ChatRequest) -> ChatResponse:
        key, payload = self.prepare(request)
        if context := current.get():
            context.attempts += 1
        try:
            response = await self.client.post(
                f"{str(self.base_url).rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {key}", **provider_headers()},
                json=payload,
                timeout=self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(504, "provider_timeout", f"{self.name} request timed out.") from exc
        except httpx.RequestError as exc:
            raise ProviderError(
                502, "provider_unavailable", f"Could not reach {self.name}."
            ) from exc

        self.check_status(response)
        try:
            return ChatResponse.model_validate(response.json())
        except (ValueError, ValidationError) as exc:
            raise ProviderError(
                502, "invalid_provider_response", f"{self.name} returned an invalid response."
            ) from exc

    @traced("gateway.provider.open_stream")
    async def open_stream(self, request: ChatRequest) -> ProviderStream:
        key, payload = self.prepare(request)
        upstream = self.client.build_request(
            "POST",
            f"{self.base_url.rstrip('/')}/chat/completions",
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "text/event-stream",
                **provider_headers(),
            },
            json=payload,
            timeout=self.timeout,
        )
        try:
            if context := current.get():
                context.attempts += 1
            response = await self.client.send(upstream, stream=True)
        except httpx.TimeoutException as exc:
            raise ProviderError(504, "provider_timeout", f"{self.name} request timed out.") from exc
        except httpx.RequestError as exc:
            raise ProviderError(
                502, "provider_unavailable", f"Could not reach {self.name}."
            ) from exc
        try:
            self.check_status(response)
            if (
                response.headers.get("content-type", "").split(";")[0].strip().lower()
                != "text/event-stream"
            ):
                raise ProviderError(
                    502, "invalid_provider_response", "Provider did not return an event stream."
                )
            return ProviderStream(response)
        except BaseException:
            with anyio.move_on_after(5, shield=True):
                await response.aclose()
            raise

    def check_status(self, response: httpx.Response):
        if response.status_code == 429:
            retry_after = response.headers.get("retry-after")
            if retry_after is not None:
                # Only forward the standard delay/date forms, never arbitrary upstream text.
                if not (retry_after.isascii() and retry_after.isdigit() and len(retry_after) <= 10):
                    try:
                        if len(retry_after) > 64 or "\r" in retry_after or "\n" in retry_after:
                            retry_after = None
                        else:
                            retry_after = format_datetime(
                                parsedate_to_datetime(retry_after), usegmt=True
                            )
                    except (ValueError, TypeError, OverflowError):
                        retry_after = None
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
