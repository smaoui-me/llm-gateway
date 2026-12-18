"""Application factory and ASGI entry point."""

from contextlib import AsyncExitStack, asynccontextmanager

import anyio
import httpx
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from llm_gateway.api.budget import router as budget_router
from llm_gateway.api.chat import router as chat_router
from llm_gateway.api.health import router
from llm_gateway.budgets.store import BudgetStore
from llm_gateway.core.auth import authenticate_operator
from llm_gateway.core.settings import Settings, load_settings
from llm_gateway.credentials.store import CredentialStore
from llm_gateway.limits.redis import RedisRateLimiter, redis_client
from llm_gateway.observability.requests import (
    RequestMetrics,
    RequestMiddleware,
    current,
    mark_error,
)
from llm_gateway.observability.tracing import Tracing, TracingMiddleware
from llm_gateway.providers.base import ProviderError
from llm_gateway.providers.groq import GroqProvider
from llm_gateway.providers.openrouter import OpenRouterProvider
from llm_gateway.resilience.circuit import CircuitBreaker
from llm_gateway.routing.router import Router


def create_app(
    settings: Settings | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    trace_exporter=None,
) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.rate_limiter = None
        app.state.budget_store = None
        app.state.redis = None
        app.state.circuit = None
        app.state.credential_store = None
        async with AsyncExitStack() as resources:
            app.state.tracing = Tracing(settings, trace_exporter)

            async def close_tracing():
                await anyio.to_thread.run_sync(app.state.tracing.shutdown)

            resources.push_async_callback(close_tracing)
            if settings.auth_mode == "postgres":
                app.state.credential_store = CredentialStore(
                    settings.database_url.get_secret_value(),
                    pool_size=settings.database_pool_size,
                    timeout=settings.database_timeout_seconds,
                )
                await app.state.credential_store.open()
                resources.push_async_callback(app.state.credential_store.close)
            if any(team.budget for team in settings.teams.values()):
                app.state.budget_store = BudgetStore(
                    settings.database_url.get_secret_value(),
                    pool_size=settings.database_pool_size,
                    timeout=settings.database_timeout_seconds,
                )
                await app.state.budget_store.open()
                resources.push_async_callback(app.state.budget_store.close)
            if settings.rate_limit_enabled or settings.circuit_enabled:
                redis = redis_client(
                    settings.redis_url.get_secret_value(),
                    timeout=settings.redis_timeout_seconds,
                    max_connections=settings.redis_max_connections,
                )
                resources.push_async_callback(redis.aclose)
                app.state.redis = redis
                if settings.circuit_enabled:
                    app.state.circuit = CircuitBreaker(redis, settings)
            if settings.rate_limit_enabled:
                app.state.rate_limiter = RedisRateLimiter(
                    redis,
                    settings.rate_limit_namespace,
                    max_in_flight=settings.redis_max_connections,
                    wait_timeout=settings.redis_timeout_seconds,
                )
            client = await resources.enter_async_context(
                httpx.AsyncClient(transport=transport, follow_redirects=False)
            )
            app.state.groq = GroqProvider(client, settings)
            app.state.router = Router(
                settings,
                {
                    "groq": app.state.groq,
                    "openrouter": OpenRouterProvider(client, settings),
                },
            )
            yield

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url="/redoc" if settings.docs_enabled else None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
    )
    app.state.settings = settings
    metrics = RequestMetrics()
    app.state.metrics = metrics
    app.add_middleware(
        RequestMiddleware, metrics=metrics, deadline_seconds=settings.request_deadline_seconds
    )
    app.add_middleware(TracingMiddleware, state=app.state)

    @app.exception_handler(ProviderError)
    async def provider_error_handler(request, exc: ProviderError):
        mark_error(exc.code)
        headers = dict(exc.headers)
        if exc.retry_after:
            headers["Retry-After"] = exc.retry_after
        if exc.status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        return JSONResponse(
            status_code=exc.status,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "request_id": current.get().id if current.get() else None,
                }
            },
            headers=headers,
        )

    app.include_router(router)
    app.include_router(chat_router)
    app.include_router(budget_router)

    @app.get("/metrics/", include_in_schema=False, dependencies=[Depends(authenticate_operator)])
    async def metrics_endpoint():
        return Response(
            generate_latest(metrics.registry), headers={"Content-Type": CONTENT_TYPE_LATEST}
        )

    return app


app = create_app()
