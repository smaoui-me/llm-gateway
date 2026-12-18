"""Bounded SSE parsing and normalization; no full-answer buffering."""

import json
from collections.abc import AsyncIterator
from time import monotonic

import httpx

from llm_gateway.observability.requests import current, mark_error
from llm_gateway.providers.base import ProviderError
from llm_gateway.resilience.circuit import FAILURES
from llm_gateway.schemas.chat import ChatChunk, Usage

MAX_EVENT_CHARS = 1_048_576


def encode_event(value: dict) -> bytes:
    return ("data: " + json.dumps(value, ensure_ascii=False) + "\n\n").encode("utf-8")


def error_payload(error: ProviderError) -> dict:
    context = current.get()
    return {
        "error": {
            "code": error.code,
            "message": error.message,
            "request_id": context.id if context else None,
        }
    }


async def event_data(response: httpx.Response) -> AsyncIterator[str | None]:
    """Accept LF/CRLF, fragmented UTF-8, multiline data, and comment heartbeats."""
    pending = ""
    data: list[str] = []
    size = 0
    async for text in response.aiter_text():
        pending += text
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            line = line.removesuffix("\r")
            size += len(line)
            if size > MAX_EVENT_CHARS:
                raise ValueError("SSE event too large")
            if not line:
                if data:
                    yield "\n".join(data)
                data = []
                size = 0
            elif line.startswith(":"):
                # Never forward arbitrary upstream comment content.
                yield None
            elif line.startswith("data:"):
                value = line[5:]
                data.append(value[1:] if value.startswith(" ") else value)
        if len(pending) + size > MAX_EVENT_CHARS:
            raise ValueError("SSE event too large")
    # No synthetic completion at EOF. The caller requires an explicit [DONE].


class ProviderStream:
    def __init__(self, response: httpx.Response):
        self.response = response
        self.usage: Usage | None = None
        self.model: str | None = None
        self.outcome = "disconnected"

    async def aclose(self):
        await self.response.aclose()

    async def events(self) -> AsyncIterator[bytes]:
        finished = False
        identity: tuple[str, str] | None = None
        try:
            async for data in event_data(self.response):
                if data is None:
                    yield b": keep-alive\n\n"
                    continue
                if data == "[DONE]":
                    if not finished:
                        raise ProviderError(
                            502, "incomplete_stream", "Provider ended without a finish reason."
                        )
                    self.outcome = "completed"
                    if context := current.get():
                        context.provider_outcome = "success"
                        context.usage = self.usage.total_tokens if self.usage else None
                    yield b"data: [DONE]\n\n"
                    return
                raw = json.loads(data)
                if not isinstance(raw, dict):
                    raise ValueError("Expected chunk object")
                if "error" in raw:
                    raise ProviderError(
                        502, "provider_stream_error", "Provider failed during streaming."
                    )
                # Groq can put usage under x_groq; clients always get top-level usage.
                if raw.get("usage") is None and isinstance(raw.get("x_groq"), dict):
                    raw["usage"] = raw["x_groq"].get("usage")
                chunk = ChatChunk.model_validate(raw)
                chunk_identity = (chunk.id, chunk.model)
                if identity is not None and identity != chunk_identity:
                    raise ValueError("Stream identity changed")
                identity = chunk_identity
                self.model = chunk.model
                for choice in chunk.choices:
                    if choice.delta.content and (context := current.get()):
                        if context.first_content_seconds is None:
                            context.first_content_seconds = monotonic() - context.started
                    if choice.finish_reason == "error":
                        raise ProviderError(
                            502, "provider_stream_error", "Provider failed during streaming."
                        )
                    if finished and choice.delta.content:
                        raise ValueError("Content after finish")
                    finished = finished or choice.finish_reason is not None
                if chunk.usage is not None:
                    self.usage = chunk.usage
                yield encode_event(chunk.model_dump(exclude_none=True))
            raise ProviderError(
                502, "incomplete_stream", "Provider disconnected before stream completion."
            )
        except httpx.TimeoutException:
            error = ProviderError(504, "provider_timeout", "Provider timed out during streaming.")
        except httpx.RequestError:
            error = ProviderError(
                502, "provider_unavailable", "Provider connection failed during streaming."
            )
        except (ValueError, UnicodeError):
            error = ProviderError(
                502, "invalid_provider_response", "Provider returned an invalid stream."
            )
        except ProviderError as exc:
            error = exc
        self.outcome = "error"
        mark_error(error.code)
        if context := current.get():
            context.provider_outcome = "failure" if error.code in FAILURES else "neutral"
        yield encode_event(error_payload(error))
        yield b"data: [DONE]\n\n"
