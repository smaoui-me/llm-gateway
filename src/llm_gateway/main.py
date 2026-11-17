"""Application factory and ASGI entry point."""

from fastapi import FastAPI
from prometheus_client import make_asgi_app

from llm_gateway.api.health import router
from llm_gateway.core.settings import Settings


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    app = FastAPI(title=settings.app_name, version="0.1.0")
    app.state.settings = settings
    app.include_router(router)
    # Baseline Python/process metrics; request instrumentation comes in Phase 4.
    app.mount("/metrics", make_asgi_app())
    return app


app = create_app()
