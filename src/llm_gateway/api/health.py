from fastapi import APIRouter

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def health() -> dict[str, str]:
    """Process liveness only; does not assert provider or Redis readiness."""
    return {"status": "ok"}
