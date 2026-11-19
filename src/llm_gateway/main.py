"""Application factory and ASGI entry point."""

from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from prometheus_client import make_asgi_app

from llm_gateway.api.chat import router as chat_router
from llm_gateway.api.health import router
from llm_gateway.core.settings import Settings
from llm_gateway.providers.groq import GroqProvider


def create_app(
    settings: Settings | None = None, *, transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            app.state.groq = GroqProvider(client, settings)
            yield

    app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.include_router(router)
    app.include_router(chat_router)
    # Baseline Python/process metrics; request instrumentation comes in Phase 4.
    app.mount("/metrics", make_asgi_app())
    return app


app = create_app()
