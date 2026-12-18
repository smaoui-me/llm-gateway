"""Authenticate gateway keys; upstream credentials are never client credentials."""

import hashlib
import hmac
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from llm_gateway.observability.tracing import traced
from llm_gateway.providers.base import ProviderError

bearer = HTTPBearer(auto_error=False)


@traced("gateway.authentication")
async def authenticate(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> str:
    teams = request.app.state.settings.teams
    if not teams:
        raise ProviderError(503, "authentication_not_configured", "No gateway teams configured.")
    if credentials is not None:
        if request.app.state.settings.auth_mode == "postgres":
            record = await request.app.state.credential_store.authenticate(credentials.credentials)
            if record is not None and record["team"] in teams:
                request.state.team_id = record["team"]
                request.state.key_id = str(record["id"])
                return record["team"]
            raise ProviderError(401, "invalid_api_key", "A valid gateway team API key is required.")
        digest = hashlib.sha256(credentials.credentials.encode()).hexdigest()
        for name, policy in teams.items():
            if hmac.compare_digest(digest, policy.api_key_sha256):
                request.state.team_id = name
                return name
    raise ProviderError(401, "invalid_api_key", "A valid gateway team API key is required.")


async def authenticate_operator(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    expected = request.app.state.settings.operator_api_key_sha256
    # Explicit development mode can leave local operational endpoints unprotected.
    if expected is None:
        return
    if credentials is not None:
        digest = hashlib.sha256(credentials.credentials.encode()).hexdigest()
        if hmac.compare_digest(digest, expected):
            return
    raise ProviderError(401, "operator_access_required", "Operator authentication is required.")
