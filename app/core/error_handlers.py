"""Translate exceptions into the standard error envelope:

    {"error": {"code": "...", "message": "...", "details": [...], "requestId": "..."}}

Internal exception messages and stack traces never reach the client.
"""

from collections.abc import Mapping

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.exceptions import AppError
from app.core.request_context import get_request_id
from app.shared.schemas import ErrorBody, ErrorDetail, ErrorResponse

_HTTP_STATUS_ERRORS: dict[int, tuple[str, str]] = {
    400: ("bad_request", "The request could not be processed."),
    401: ("authentication_required", "Authentication is required."),
    403: ("permission_denied", "You do not have permission to perform this action."),
    404: ("not_found", "The requested resource was not found."),
    405: ("method_not_allowed", "This HTTP method is not allowed for this resource."),
    413: ("request_too_large", "The request body is too large."),
    415: ("unsupported_media_type", "The request content type is not supported."),
    429: ("rate_limited", "Too many requests. Please slow down."),
}


def error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    details: list[ErrorDetail] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    body = ErrorResponse(
        error=ErrorBody(code=code, message=message, details=details, request_id=get_request_id())
    )
    return JSONResponse(
        status_code=status_code,
        content=body.model_dump(mode="json", by_alias=True, exclude_none=True),
        headers=headers,
    )


async def _handle_app_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AppError)  # noqa: S101 - narrowing for the type checker
    details = [ErrorDetail(**item) for item in exc.details] if exc.details else None
    return error_response(
        exc.status_code, exc.error_code, exc.message, details=details, headers=exc.headers
    )


async def _handle_validation_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)  # noqa: S101
    # Only location, message and type are returned: the rejected input itself is never
    # echoed back, as it may contain secrets or personal data.
    details = [
        ErrorDetail(
            field=".".join(str(part) for part in error.get("loc", ())),
            message=str(error.get("msg", "Invalid value")),
            type=str(error.get("type", "value_error")),
        )
        for error in exc.errors()
    ]
    return error_response(
        422, "validation_error", "The request contains invalid data.", details=details
    )


async def _handle_http_exception(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)  # noqa: S101
    code, message = _HTTP_STATUS_ERRORS.get(
        exc.status_code, ("http_error", "The request could not be completed.")
    )
    return error_response(exc.status_code, code, message, headers=exc.headers)


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _handle_app_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    # Unhandled exceptions are caught by UnhandledErrorMiddleware (see app.core.middleware),
    # which runs inside the request-context and CORS middleware so 500s keep both.
