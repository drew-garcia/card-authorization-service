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
                for client in get_api_credentials().values():
                    if compare_digest(token, client.key.get_secret_value()):
                        principal = client
        if principal is None:
            request.state.api_access = (
                "invalid" if "authorization" in request.headers else "missing"
            )
            raise HTTPException(
                401,
                "Invalid or missing API key",
                headers={"WWW-Authenticate": "Bearer"},
            )
        request.state.api_client_id = principal.id
        request.state.api_role = principal.role
        if principal.role != "admin" and principal.role not in roles:
            request.state.api_access = "role_denied"
            raise HTTPException(403, "Insufficient permissions")
        request.state.api_access = "granted"

    return check
