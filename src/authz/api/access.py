"""Bearer credentials for service callers. No database or Redis dependency."""

from collections.abc import Awaitable, Callable
from secrets import compare_digest
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from authz.settings import ApiRole, get_api_credentials

_bearer = HTTPBearer(auto_error=False, description="Service API key")
ACCESS_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"description": "Missing or invalid bearer key"},
    403: {"description": "Insufficient permissions"},
}


def require(*roles: ApiRole) -> Callable[..., Awaitable[None]]:
    """Administrators have all permissions. Other roles require an explicit grant."""

    async def check(
        request: Request,
        bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> None:
        principal = None
        if bearer and len(request.headers.getlist("authorization")) == 1:
            token = bearer.credentials
            if token.isascii() and len(token) <= 128:
                for role, key in get_api_credentials().items():
                    if compare_digest(token, key.get_secret_value()):
                        principal = role
        if principal is None:
            raise HTTPException(
                401,
                "Invalid or missing API key",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if principal != "admin" and principal not in roles:
            raise HTTPException(403, "Insufficient permissions")

    return check
