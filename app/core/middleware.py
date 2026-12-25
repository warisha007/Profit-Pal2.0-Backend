"""Pure ASGI middleware (no BaseHTTPMiddleware, so streaming and contextvars behave correctly).

Order, outermost first (see app.main): RequestContext -> CORS -> UnhandledError -> BodySizeLimit.
"""

import logging
import re
import time

import anyio
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.error_handlers import error_response
from app.core.request_context import (
    REQUEST_ID_HEADER,
    bind_request_id,
    reset_request_id,
    resolve_request_id,
)
from app.modules.security import service as security

logger = logging.getLogger("app.request")

_SECURITY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Cache-Control", "no-store"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
)
# The API serves data, not pages, so nothing on it may load or run anything: this also covers a
# JSON error opened as a page. The printable invoice is the one HTML page and may style itself.
_CSP_API = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
_CSP_PAGE = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"
_HSTS = ("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
_QUIET_PATH_PREFIX = "/health"


class RequestContextMiddleware:
    """Assigns a request ID, adds security headers and writes one log line per request."""

    def __init__(self, app: ASGIApp, *, enable_hsts: bool) -> None:
        self.app = app
        self.headers = (*_SECURITY_HEADERS, _HSTS) if enable_hsts else _SECURITY_HEADERS

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = resolve_request_id(Headers(scope=scope).get(REQUEST_ID_HEADER))
        scope.setdefault("state", {})["request_id"] = request_id
        context_token = bind_request_id(request_id)
        started_at = time.perf_counter()
        status_code = 500

        async def send_with_headers(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = MutableHeaders(scope=message)
                headers[REQUEST_ID_HEADER] = request_id
                for name, value in self.headers:
                    headers.setdefault(name, value)
                page = headers.get("content-type", "").startswith("text/html")
                headers.setdefault("Content-Security-Policy", _CSP_PAGE if page else _CSP_API)
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        finally:
            path: str = scope["path"]
            if security.count_request(path, status_code):
                factory = getattr(scope["app"].state, "session_factory", None)
                if factory is not None:
                    await anyio.to_thread.run_sync(security.flush_activity, factory)
            level = logging.DEBUG if path.startswith(_QUIET_PATH_PREFIX) else logging.INFO
            # The query string is deliberately not logged: it can carry tokens or personal data.
            logger.log(
                level,
                "request completed",
                extra={
                    "method": scope["method"],
                    "path": path,
                    "status": status_code,
                    "duration_ms": round((time.perf_counter() - started_at) * 1000, 1),
                },
            )
            reset_request_id(context_token)


class UnhandledErrorMiddleware:
    """Last line of defence: log unexpected exceptions and return a generic 500 envelope."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception:
            logger.exception("unhandled error while processing request")
            if response_started:
                raise  # headers already sent; let the server abort the connection
            response = error_response(500, "internal_error", "An unexpected error occurred.")
            await response(scope, receive, send)


class BodySizeLimitMiddleware:
    """Rejects request bodies above a fixed size, whether or not Content-Length is declared.

    File uploads (POST to a path matching `upload_path`) get the larger `upload_max_bytes`.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_bytes: int,
        upload_max_bytes: int | None = None,
        upload_path: re.Pattern[str] | None = None,
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.upload_max_bytes = upload_max_bytes or max_bytes
        self.upload_path = upload_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        is_upload = (
            self.upload_path is not None
            and scope["method"] == "POST"
            and self.upload_path.fullmatch(scope["path"]) is not None
        )
        limit = self.upload_max_bytes if is_upload else self.max_bytes
        declared = Headers(scope=scope).get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            response = error_response(413, "request_too_large", "The request body is too large.")
            await response(scope, receive, send)
            return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # FastAPI re-raises HTTPException from body reading unchanged, so this
                    # surfaces as a standard 413 error envelope.
                    raise HTTPException(status_code=413)
            return message

        await self.app(scope, limited_receive, send)
