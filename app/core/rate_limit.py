"""Request rate limiting.

Two layers, both fixed one-minute windows held in this process:
- by network address, in middleware: stops floods before any work is done (generous: shared
  offices and mobile networks put many people behind one address);
- by signed-in account, in the auth dependency: the real fair-use limit, which can't be dodged by
  changing address, with a stricter bucket for the expensive actions (AI, imports, exports).

The windows live in memory, so each server process counts on its own. With one Render instance
that is exact; with several instances the effective limit is per instance (put a shared store such
as Redis behind `FixedWindowLimiter` if you scale out). A failure here never blocks traffic.
"""

import re
import threading
import time
from collections.abc import Mapping

from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.error_handlers import error_response
from app.core.exceptions import RateLimitedError

WINDOW_SECONDS = 60.0
_MAX_KEYS = 50_000
# Paths that are never limited: health checks (the platform polls them) and payment webhooks (they
# are signed, and a provider retrying must not be refused).
_EXEMPT = ("/health", "/api/v1/webhooks/")
# Expensive actions: the AI assistant and quick entry, imports, exports, support messages.
HEAVY_PATH = re.compile(r"/api/v1/(assistant|quick-entry|imports|exports|support)(/|$)")


class FixedWindowLimiter:
    """Counts hits per key in fixed windows; `hit` says whether this one is allowed."""

    def __init__(self, limit: int, window: float = WINDOW_SECONDS) -> None:
        self.limit = limit
        self.window = window
        self._lock = threading.Lock()
        self._hits: dict[str, tuple[float, int]] = {}

    def hit(self, key: str, now: float | None = None) -> tuple[bool, int]:
        """(allowed, seconds until the window resets)."""
        moment = time.monotonic() if now is None else now
        with self._lock:
            started, count = self._hits.get(key, (moment, 0))
            if moment - started >= self.window:
                started, count = moment, 0
            count += 1
            if len(self._hits) >= _MAX_KEYS and key not in self._hits:
                self._sweep(moment)
            self._hits[key] = (started, count)
            retry = max(1, int(started + self.window - moment) + 1)
            return count <= self.limit, retry

    def _sweep(self, moment: float) -> None:
        self._hits = {k: v for k, v in self._hits.items() if moment - v[0] < self.window}
        if len(self._hits) >= _MAX_KEYS:  # still full of live keys: start over rather than grow
            self._hits.clear()


class RateLimits:
    """The limiters of one application, built from its settings."""

    def __init__(self, *, per_ip: int, per_user: int, heavy: int) -> None:
        self.ip = FixedWindowLimiter(per_ip)
        self.ip_heavy = FixedWindowLimiter(heavy)
        self.user = FixedWindowLimiter(per_user)
        self.user_heavy = FixedWindowLimiter(heavy)

    def check_user(self, user_id: str, path: str, method: str) -> None:
        """Raises RateLimitedError (429) when this account is over its limit."""
        heavy = method != "GET" and HEAVY_PATH.match(path) is not None
        for limiter, key in (
            (self.user, user_id),
            (self.user_heavy, user_id) if heavy else (None, ""),
        ):
            if limiter is None:
                continue
            allowed, retry = limiter.hit(key)
            if not allowed:
                raise RateLimitedError(headers={"Retry-After": str(retry)})


class RateLimitMiddleware:
    """Refuses a network address that sends too many requests in a minute."""

    def __init__(self, app: ASGIApp, *, limits: RateLimits) -> None:
        self.app = app
        self.limits = limits

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(_EXEMPT):
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        address = client[0] if client else "unknown"
        buckets = [self.limits.ip]
        if scope["method"] != "GET" and HEAVY_PATH.match(scope["path"]):
            buckets.append(self.limits.ip_heavy)
        for limiter in buckets:
            allowed, retry = limiter.hit(address)
            if not allowed:
                response = error_response(
                    429,
                    "rate_limited",
                    "Too many requests. Please slow down and try again shortly.",
                    headers=_retry_headers(retry),
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _retry_headers(seconds: int) -> Mapping[str, str]:
    return {"Retry-After": str(seconds)}
