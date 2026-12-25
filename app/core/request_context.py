"""Per-request context (currently the request ID) shared with logging via a ContextVar."""

import re
import uuid
from contextvars import ContextVar

REQUEST_ID_HEADER = "X-Request-ID"
_VALID_INCOMING_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")

_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)


def get_request_id() -> str | None:
    return _request_id.get()


def bind_request_id(request_id: str) -> object:
    return _request_id.set(request_id)


def reset_request_id(token: object) -> None:
    _request_id.reset(token)  # type: ignore[arg-type]


def resolve_request_id(incoming: str | None) -> str:
    """Reuse a well-formed upstream ID (for tracing across services), otherwise mint one.

    Malformed values are discarded rather than echoed, so clients cannot inject log content.
    """
    if incoming and _VALID_INCOMING_ID.fullmatch(incoming):
        return incoming
    return uuid.uuid4().hex
