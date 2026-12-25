"""Checks that run before every /admin request, on top of each route's own permission.

1. Rate limit per account (slows down scripted abuse and scraping).
2. Platform staff only; a normal account's attempt is refused and recorded in the audit log.
3. IP allow-list, when the super admin has set one.
4. Recent sign-in: staff must have entered their password (or other sign-in proof) within
   `admin_reauth_hours`. Refreshing a session doesn't count, so a stolen long-lived session
   can't be used on the admin dashboard indefinitely.
"""

import threading
import time
import uuid
from collections import deque
from datetime import UTC, datetime, timedelta

from fastapi import Request

from app.api.dependencies import CurrentUser, DbSession, Identity, request_context
from app.core.exceptions import PermissionDeniedError, RateLimitedError
from app.modules.platform.service import audit, ip_allowed, setting
from app.modules.security import service as security
from app.modules.security.models import Severity
from app.modules.users.models import PlatformRole

READS_PER_MINUTE = 240
WRITES_PER_MINUTE = 30

_lock = threading.Lock()
_recent: dict[tuple[uuid.UUID, bool], deque[float]] = {}


def _rate_limit(user_id: uuid.UUID, write: bool) -> None:
    limit = WRITES_PER_MINUTE if write else READS_PER_MINUTE
    now = time.monotonic()
    with _lock:
        calls = _recent.setdefault((user_id, write), deque())
        while calls and now - calls[0] > 60:
            calls.popleft()
        if len(calls) >= limit:
            raise RateLimitedError(headers={"Retry-After": "60"})
        calls.append(now)


def client_ip(request: Request) -> str | None:
    # The direct peer. Behind a proxy, run uvicorn with --proxy-headers and
    # --forwarded-allow-ips set to that proxy only, so this can't be spoofed by clients.
    return request.client.host if request.client else None


def admin_guard(
    request: Request, identity: Identity, user: CurrentUser, session: DbSession
) -> None:
    ctx = request_context(request)
    try:
        _rate_limit(user.id, request.method not in {"GET", "HEAD", "OPTIONS"})
    except RateLimitedError:
        security.record(session, "rate_limited", Severity.WARNING, user=user, context=ctx)
        raise
    ip = client_ip(request)
    if user.platform_role is PlatformRole.USER:
        security.record(
            session, "admin_access_denied", Severity.DANGER, user=user, context=ctx, commit=False
        )
        audit(
            session, user, "admin_access_denied", "path", None, path=request.url.path[:200], ip=ip
        )
        session.commit()
        raise PermissionDeniedError("This area is for platform staff only.")
    if not ip_allowed(str(setting(session, "admin_ip_allowlist")), ip):
        security.record(
            session, "admin_ip_blocked", Severity.DANGER, user=user, context=ctx, commit=False
        )
        audit(session, user, "admin_ip_blocked", "path", None, path=request.url.path[:200], ip=ip)
        session.commit()
        raise PermissionDeniedError(
            "The admin dashboard can't be opened from this network.", code="ip_not_allowed"
        )
    max_age = timedelta(hours=int(setting(session, "admin_reauth_hours")))
    signed_in = identity.authenticated_at
    if signed_in is None or datetime.now(UTC) - signed_in > max_age:
        security.record(session, "admin_reauth_required", Severity.INFO, user=user, context=ctx)
        raise PermissionDeniedError(
            "For security, sign in again to open the admin dashboard.", code="reauth_required"
        )
