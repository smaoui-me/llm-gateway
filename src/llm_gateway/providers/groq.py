import httpx

from llm_gateway.core.settings import Settings
from llm_gateway.providers.compatible import CompatibleProvider


class GroqProvider(CompatibleProvider):
    def __init__(self, client: httpx.AsyncClient, settings: Settings):
        super().__init__(
            client,
            name="Groq",
            key=settings.groq_api_key,
            base_url=str(settings.groq_base_url),
            model=settings.groq_model,
            timeout=settings.provider_timeout_seconds,
        )
