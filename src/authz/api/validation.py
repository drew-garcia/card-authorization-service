"""Public validation errors for business requests."""

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel


class ValidationIssue(BaseModel):
    loc: list[str | int]
    type: str
    msg: str


class ValidationResponse(BaseModel):
    detail: list[ValidationIssue]


# Validator messages and context can interpolate rejected values. Use fixed
# text even when an error code is new or comes from a custom validator.
_MESSAGES = {
    "extra_forbidden": "Unexpected field",
    "missing": "Field required",
    "json_invalid": "Invalid JSON",
    "model_attributes_type": "Expected a JSON object",
    "int_type": "Expected an integer",
    "greater_than": "Value must be greater than the minimum",
    "greater_than_equal": "Value is below the minimum",
    "less_than_equal": "Value exceeds the maximum",
    "literal_error": "Value is not an allowed option",
    "string_type": "Expected a string",
    "string_too_short": "String is too short",
    "string_too_long": "String is too long",
    "string_pattern_mismatch": "Invalid string format",
    "uuid_parsing": "Invalid UUID",
    "url_parsing": "Invalid URL",
    "url_scheme": "Expected an HTTP or HTTPS URL",
    "url_too_long": "URL is too long",
}


async def validation_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):
        raise exc

    issues: list[ValidationIssue] = []
    for error in exc.errors():
        code: str = error["type"]
        loc: list[str | int] = list(error["loc"])
        if code == "extra_forbidden":
            # The last component is a caller-supplied key, not a schema field.
            loc = loc[:-1]
        message = _MESSAGES.get(code, "Invalid value")
        if code == "value_error" and loc == ["body", "url"]:
            message = "Webhook URLs must not contain credentials"
        issues.append(ValidationIssue(loc=loc, type=code, msg=message))
    return JSONResponse(
        status_code=422, content=ValidationResponse(detail=issues).model_dump()
    )
