from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError

from llm_gateway.core.auth import authenticate_operator
from llm_gateway.providers.base import ProviderError

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def health() -> dict[str, str]:
    """Process liveness only; does not assert provider or Redis readiness."""
    return {"status": "ok"}


@router.get("/readyz", dependencies=[Depends(authenticate_operator)])
async def ready(request: Request):
    """Local dependencies and configuration only; never spend tokens probing a provider."""
    state = request.app.state
    checks = {}
    configured = {p for team in state.settings.teams.values() for p in team.allowed_providers}
    checks["configuration"] = (
        "ok"
        if configured
        and all(
            getattr(state.settings, f"{p}_api_key").get_secret_value().strip() for p in configured
        )
        else "unavailable"
    )
    if state.redis is not None:
        try:
            await state.redis.ping()
            checks["redis"] = "ok"
        except (RedisError, OSError):
            checks["redis"] = "unavailable"
    if state.budget_store is not None:
        try:
            await state.budget_store.ready()
            checks["postgres"] = "ok"
        except ProviderError:
            checks["postgres"] = "unavailable"
    if state.credential_store is not None:
        try:
            await state.credential_store.ready()
            checks["credentials"] = "ok"
        except ProviderError:
            checks["credentials"] = "unavailable"
    success = all(value == "ok" for value in checks.values())
    return JSONResponse(
        {"status": "ready" if success else "not_ready", "checks": checks},
        status_code=200 if success else 503,
    )
