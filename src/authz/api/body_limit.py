"""Bound the bytes FastAPI collects before decoding a request body."""

from fastapi import HTTPException, Request
from starlette.types import Message

TOO_LARGE = "Request body exceeds the configured byte limit"


def limit_body(request: Request, limit: int) -> Request:
    """Reject known oversize bodies immediately and enforce the actual size too."""
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdecimal():
            raise HTTPException(400, "Invalid Content-Length")
        # Avoid converting an arbitrarily long decimal header to an integer.
        digits = length.lstrip("0")
        if len(digits) > len(str(limit)) or int(digits or "0") > limit:
            raise HTTPException(413, TOO_LARGE)

    remaining = limit

    async def receive() -> Message:
        nonlocal remaining
        message = await request.receive()
        if message["type"] == "http.request":
            remaining -= len(message.get("body", b""))
            if remaining < 0:
                raise HTTPException(413, TOO_LARGE)
        return message

    # Preserve request state and routing while wrapping the original ASGI stream.
    return Request(request.scope, receive=receive)
