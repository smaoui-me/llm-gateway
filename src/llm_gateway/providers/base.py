from typing import TYPE_CHECKING, Protocol

from llm_gateway.schemas.chat import ChatRequest, ChatResponse

if TYPE_CHECKING:
    from llm_gateway.providers.stream import ProviderStream


class ProviderError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        retry_after: str | None = None,
        *,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after
        self.headers = headers or {}


class Provider(Protocol):
    def validate(self, request: ChatRequest) -> None: ...

    async def complete(self, request: ChatRequest) -> ChatResponse: ...

    async def open_stream(self, request: ChatRequest) -> "ProviderStream": ...
