"""Records security events, raises suspicious-activity alerts, counts API activity, and answers
whether a feature is switched on.

Events from unauthenticated traffic (bad tokens) are throttled per IP address, so a flood of
requests can't turn into a flood of database writes.
"""

import logging
import threading
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.core.exceptions import PermissionDeniedError
from app.modules.activity.models import LoginEvent
from app.modules.security.models import (
    AlertStatus,
    ApiActivity,
    FeatureFlag,
    FeatureOverride,
    SecurityAlert,
    SecurityEvent,
    Severity,
)
from app.modules.users.models import PlatformRole, User

logger = logging.getLogger(__name__)

# --- Events --------------------------------------------------------------------------------

MAX_EVENTS_PER_SOURCE_MINUTE = 30  # per (kind, IP or account); the rest are only counted

_throttle_lock = threading.Lock()
_throttle: dict[tuple[str, str], tuple[float, int]] = {}


def _allowed(kind: str, source: str) -> bool:
    now = time.monotonic()
    with _throttle_lock:
        started, count = _throttle.get((kind, source), (now, 0))
        if now - started > 60:
            started, count = now, 0
        _throttle[(kind, source)] = (started, count + 1)
        if len(_throttle) > 10_000:  # forget old sources
            for key in [k for k, (s, _) in _throttle.items() if now - s > 60]:
                del _throttle[key]
        return count < MAX_EVENTS_PER_SOURCE_MINUTE


@dataclass(frozen=True)
class Context:
    ip: str | None = None
    user_agent: str | None = None
    path: str | None = None


def record(
    session: Session,
    kind: str,
    severity: Severity,
    *,
    user: User | None = None,
    user_id: uuid.UUID | None = None,
    context: Context = Context(),
    commit: bool = True,
    **details: Any,
) -> None:
    """Stores an event and runs the matching detection rule. Never fails the request."""
    uid = user.id if user is not None else user_id
    if not _allowed(kind, str(uid or context.ip)):
        return
    _store(session, kind, severity, uid, context, commit, details)


def _store(
    session: Session,
    kind: str,
    severity: Severity,
    uid: uuid.UUID | None,
    context: Context,
    commit: bool,
    details: dict[str, Any],
) -> None:
    try:
        # A savepoint: if recording fails, only the event is undone, never the caller's work.
        with session.begin_nested():
            session.add(
                SecurityEvent(
                    kind=kind,
                    severity=severity,
                    user_id=uid,
                    ip=(context.ip or None) and context.ip[:64],
                    user_agent=(context.user_agent or None) and context.user_agent[:300],
                    path=(context.path or None) and context.path[:200],
                    details=details,
                )
            )
            session.flush()
            rule = RULES.get(kind)
            if rule is not None:
                rule(session, uid, context)
    except Exception:
        logger.exception("could not record a security event")
        return
    if commit:
        try:
            session.commit()
        except Exception:
            session.rollback()
            logger.exception("could not save a security event")


# Events caused by unauthenticated traffic are written by a background worker: a request with a bad
# token must be refused at once, even when the database is slow or down. Throttled per source, and
# dropped (never queued without limit) when the worker is behind.
_events_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="security-events")
_PENDING_LIMIT = 200
_pending = 0


def record_in_background(
    session_factory: sessionmaker[Session],
    kind: str,
    severity: Severity,
    *,
    context: Context = Context(),
    **details: Any,
) -> None:
    global _pending
    if not _allowed(kind, str(context.ip)):
        return
    with _throttle_lock:
        if _pending >= _PENDING_LIMIT:
            return
        _pending += 1

    def work() -> None:
        global _pending
        try:
            with session_factory() as session:
                _store(session, kind, severity, None, context, True, details)
        except Exception:
            logger.exception("could not record a security event")
        finally:
            with _throttle_lock:
                _pending -= 1

    _events_pool.submit(work)


def wait_for_background_events(timeout: float = 30) -> None:
    """Returns once every queued event has been written (used by tests and shutdown)."""
    _events_pool.submit(lambda: None).result(timeout=timeout)


# --- Detection rules ---------------------------------------------------------------------------


def raise_alert(
    session: Session,
    rule: str,
    key: str,
    severity: Severity,
    title: str,
    *,
    user_id: uuid.UUID | None = None,
    **details: Any,
) -> None:
    """Opens an alert, or adds to the open one for the same rule and subject."""
    now = datetime.now(UTC)
    alert = session.scalar(
        select(SecurityAlert).where(
            SecurityAlert.rule == rule,
            SecurityAlert.subject_key == key,
            SecurityAlert.status == AlertStatus.OPEN,
        )
    )
    if alert is None:
        session.add(
            SecurityAlert(
                rule=rule,
                subject_key=key[:120],
                severity=severity,
                title=title,
                details=details,
                user_id=user_id,
                status=AlertStatus.OPEN,
                first_seen=now,
                last_seen=now,
            )
        )
    else:
        alert.count += 1
        alert.last_seen = now
        alert.details = {**alert.details, **details}


def _recent(session: Session, kind: str, since: timedelta, **where: Any) -> int:
    query = select(func.count()).where(
        SecurityEvent.kind == kind, SecurityEvent.created_at >= datetime.now(UTC) - since
    )
    for column, value in where.items():
        query = query.where(getattr(SecurityEvent, column) == value)
    return session.scalar(query) or 0


def _token_probing(session: Session, user_id: uuid.UUID | None, ctx: Context) -> None:
    if ctx.ip and _recent(session, "invalid_token", timedelta(minutes=10), ip=ctx.ip) >= 20:
        raise_alert(
            session,
            "token_probing",
            ctx.ip,
            Severity.DANGER,
            f"Many invalid sign-in tokens from {ctx.ip}",
            ip=ctx.ip,
        )


def _admin_probing(session: Session, user_id: uuid.UUID | None, ctx: Context) -> None:
    if (
        user_id
        and _recent(session, "admin_access_denied", timedelta(hours=1), user_id=user_id) >= 3
    ):
        raise_alert(
            session,
            "admin_probing",
            str(user_id),
            Severity.DANGER,
            "A customer account keeps trying the admin dashboard",
            user_id=user_id,
            ip=ctx.ip,
        )


def _rate_limited(session: Session, user_id: uuid.UUID | None, ctx: Context) -> None:
    if user_id and _recent(session, "rate_limited", timedelta(hours=1), user_id=user_id) >= 3:
        raise_alert(
            session,
            "request_flood",
            str(user_id),
            Severity.WARNING,
            "An account keeps hitting the request limit",
            user_id=user_id,
            ip=ctx.ip,
        )


def _exports(session: Session, user_id: uuid.UUID | None, ctx: Context) -> None:
    if user_id and _recent(session, "data_exported", timedelta(days=1), user_id=user_id) >= 10:
        raise_alert(
            session,
            "export_volume",
            str(user_id),
            Severity.WARNING,
            "Unusually many data exports by one account today",
            user_id=user_id,
        )


RULES = {
    "invalid_token": _token_probing,
    "admin_access_denied": _admin_probing,
    "rate_limited": _rate_limited,
    "data_exported": _exports,
}


def check_sign_in(session: Session, user: User, ip: str | None, user_agent: str | None) -> None:
    """After a new sign-in: staff on a new device, or one account from many addresses."""
    ctx = Context(ip=ip, user_agent=user_agent)
    if user.platform_role is not PlatformRole.USER and ip:
        seen_before = session.scalar(
            select(func.count()).where(
                LoginEvent.user_id == user.id,
                LoginEvent.ip == ip,
                LoginEvent.user_agent == user_agent,
            )
        )
        earlier = session.scalar(select(func.count()).where(LoginEvent.user_id == user.id))
        # The sign-in being recorded counts once; more than one earlier sign-in, none like this.
        if (seen_before or 0) <= 1 and (earlier or 0) > 1:
            record(
                session,
                "staff_new_device",
                Severity.WARNING,
                user=user,
                context=ctx,
                commit=False,
            )
            raise_alert(
                session,
                "staff_new_device",
                f"{user.id}:{ip}",
                Severity.WARNING,
                f"Staff account {user.email} signed in from a new device or address",
                user_id=user.id,
                ip=ip,
            )
    addresses = session.scalar(
        select(func.count(func.distinct(LoginEvent.ip))).where(
            LoginEvent.user_id == user.id,
            LoginEvent.signed_in_at >= datetime.now(UTC) - timedelta(days=1),
        )
    )
    if (addresses or 0) >= 4:
        raise_alert(
            session,
            "many_addresses",
            str(user.id),
            Severity.WARNING,
            f"{user.email} signed in from {addresses} addresses in a day",
            user_id=user.id,
        )


# --- API activity ------------------------------------------------------------------------------

FLUSH_EVERY_SECONDS = 60
_activity_lock = threading.Lock()
_activity: dict[tuple[datetime, str, str], int] = defaultdict(int)
_last_flush = time.monotonic()


def count_request(path: str, status: int) -> bool:
    """Counts one API request; returns True when it's time to write the counts."""
    parts = path.split("/")
    # /api/v1/<area>/... ; anything else (health, docs) isn't counted.
    if len(parts) < 4 or parts[1] != "api":
        return False
    area = parts[3][:40] or "root"
    result = f"{status // 100}xx"
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    with _activity_lock:
        _activity[(hour, area, result)] += 1
        return time.monotonic() - _last_flush >= FLUSH_EVERY_SECONDS


def flush_activity(session_factory: sessionmaker[Session]) -> None:
    global _last_flush
    with _activity_lock:
        pending = dict(_activity)
        _activity.clear()
        _last_flush = time.monotonic()
    if not pending:
        return
    try:
        with session_factory() as session:
            for (hour, area, result), count in pending.items():
                session.execute(
                    insert(ApiActivity)
                    .values(hour=hour, area=area, result=result, count=count)
                    .on_conflict_do_update(
                        index_elements=["hour", "area", "result"],
                        set_={"count": ApiActivity.count + count},
                    )
                )
            session.commit()
    except Exception:
        logger.exception("could not store API activity")


# --- Feature flags -------------------------------------------------------------------------------

# Exports are never switched off: customers can always download their own data.
FEATURES: dict[str, tuple[str, str]] = {
    "scenarios": ("Scenarios & budgets", "What-if scenarios and budgets"),
    "imports": ("Imports", "Excel / CSV import"),
    "alerts": ("Alerts", "Rule-based alerts and their settings"),
    "sales_orders": ("Sales orders", "Orders with several products"),
}


def feature_enabled(session: Session, key: str, business_id: uuid.UUID | None) -> bool:
    if business_id is not None:
        override = session.get(FeatureOverride, (key, business_id))
        if override is not None:
            return override.enabled
    flag = session.get(FeatureFlag, key)
    return True if flag is None else flag.enabled


def features_for(session: Session, business_id: uuid.UUID | None) -> dict[str, bool]:
    return {key: feature_enabled(session, key, business_id) for key in FEATURES}


def require_feature_enabled(session: Session, key: str, business_id: uuid.UUID | None) -> None:
    if not feature_enabled(session, key, business_id):
        raise PermissionDeniedError(
            f"{FEATURES[key][0]} is switched off for now.", code="feature_disabled"
        )
