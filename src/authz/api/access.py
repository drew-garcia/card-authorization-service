"""Bearer credentials for service callers. No database or Redis dependency."""

from collections.abc import Callable, Coroutine
from secrets import compare_digest
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from authz.api.body_limit import TOO_LARGE, limit_body
from authz.api.deps import SessionClosingRoute
from authz.settings import ApiRole, get_api_credentials, get_settings

_bearer = HTTPBearer(auto_error=False, description="Service API key")
ACCESS_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"description": "Missing or invalid bearer key"},
    403: {"description": "Insufficient permissions"},
}


class RequireRole:
    """Administrators have all permissions. Other roles require an explicit grant."""

    def __init__(self, *roles: ApiRole) -> None:
        self.roles = roles

    async def __call__(
        self,
        request: Request,
        bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> None:
        # FastAPI also runs this dependency after parsing. Reuse only a grant
        # by this exact policy on this request, never a caller-supplied ID.
        if getattr(request.state, "granted_policy", None) is self:
            return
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
        if principal.role != "admin" and principal.role not in self.roles:
            request.state.api_access = "role_denied"
            raise HTTPException(403, "Insufficient permissions")
        request.state.api_access = "granted"
        request.state.granted_policy = self


class ProtectedRoute(SessionClosingRoute):
    """Run the route's declared policy before FastAPI buffers or decodes JSON."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()
        policies = [
            dep.dependency
            for dep in self.dependencies
            if isinstance(dep.dependency, RequireRole)
        ]
        if len(policies) != 1:
            raise ValueError("Declare one RequireRole on the protected route or router")
        policy = policies[0]
        has_body = self.body_field is not None
        if has_body:
            self.responses = {**self.responses, 413: {"description": TOO_LARGE}}

        async def authorize_then_handle(request: Request) -> Response:
            await policy(request, await _bearer(request))
            if has_body:
                request = limit_body(request, get_settings().max_request_body_bytes)
            return await handle(request)

        return authorize_then_handle
