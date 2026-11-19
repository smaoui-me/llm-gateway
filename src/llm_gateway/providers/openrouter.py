import httpx

from llm_gateway.core.settings import Settings
from llm_gateway.providers.compatible import CompatibleProvider


class OpenRouterProvider(CompatibleProvider):
    def __init__(self, client: httpx.AsyncClient, settings: Settings):
        super().__init__(
            client,
            name="OpenRouter",
            key=settings.openrouter_api_key,
            base_url=str(settings.openrouter_base_url),
            model=settings.openrouter_model,
            timeout=settings.provider_timeout_seconds,
        )
