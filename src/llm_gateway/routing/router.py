from llm_gateway.core.settings import Settings
from llm_gateway.providers.base import Provider, ProviderError
from llm_gateway.schemas.chat import ChatRequest, ChatResponse


class Router:
    def __init__(self, settings: Settings, providers: dict[str, Provider]):
        self.settings = settings
        self.providers = providers

    async def complete(self, request: ChatRequest, team: str) -> tuple[str, ChatResponse]:
        provider = request.provider or self.settings.default_provider
        if provider not in self.settings.teams[team].allowed_providers:
            raise ProviderError(403, "provider_forbidden", "Team cannot use this provider.")
        return provider, await self.providers[provider].complete(request)
