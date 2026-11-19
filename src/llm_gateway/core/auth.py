"""Authenticate gateway keys; upstream credentials are never client credentials."""

import hashlib
import hmac
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from llm_gateway.providers.base import ProviderError

bearer = HTTPBearer(auto_error=False)


async def authenticate(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> str:
    teams = request.app.state.settings.teams
    if not teams:
        raise ProviderError(503, "authentication_not_configured", "No gateway teams configured.")
    if credentials is not None:
        digest = hashlib.sha256(credentials.credentials.encode()).hexdigest()
        for name, policy in teams.items():
            if hmac.compare_digest(digest, policy.api_key_sha256):
                request.state.team_id = name
                return name
    raise ProviderError(401, "invalid_api_key", "A valid gateway team API key is required.")
