from llm_gateway.core.settings import Settings
from llm_gateway.providers.base import Provider, ProviderError
from llm_gateway.schemas.chat import ChatRequest, ChatResponse


class Router:
    def __init__(self, settings: Settings, providers: dict[str, Provider]):
        self.settings = settings
        self.providers = providers

    def select(self, request: ChatRequest, team: str) -> tuple[str, Provider]:
        provider = request.provider or self.settings.default_provider
        if provider not in self.settings.teams[team].allowed_providers:
            raise ProviderError(403, "provider_forbidden", "Team cannot use this provider.")
        return provider, self.providers[provider]

    async def complete(self, request: ChatRequest, team: str) -> tuple[str, ChatResponse]:
        name, provider = self.select(request, team)
        return name, await provider.complete(request)
