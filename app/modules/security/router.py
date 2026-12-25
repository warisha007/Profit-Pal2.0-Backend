"""Security monitoring and feature flags for staff (/admin/security, /admin/features), and the
features a signed-in account has (/platform/features)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from sqlalchemy import func, select

from app.api.dependencies import Access, DbSession, require_permission
from app.core.exceptions import NotFoundError
from app.modules.access.permissions import Permission
from app.modules.access.service import AccessContext
from app.modules.businesses.models import Business
from app.modules.platform.guard import admin_guard
from app.modules.platform.service import audit
from app.modules.security import service
from app.modules.security.models import (
    AlertStatus,
    ApiActivity,
    FeatureFlag,
    FeatureOverride,
    SecurityAlert,
    SecurityEvent,
    Severity,
)
from app.modules.users.models import User
from app.shared.schemas import RequestSchema
from app.shared.text import PrintableText

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(admin_guard)])
public_router = APIRouter(prefix="/platform", tags=["platform"])

AuditView = Annotated[AccessContext, require_permission(Permission.AUDIT_VIEW)]
View = Annotated[AccessContext, require_permission(Permission.PLATFORM_VIEW)]
SettingsManage = Annotated[AccessContext, require_permission(Permission.SETTINGS_MANAGE)]

# Event kinds shown together on the Security page.
GROUPS: dict[str, tuple[str, ...]] = {
    "access": (
        "invalid_token",
        "admin_access_denied",
        "admin_ip_blocked",
        "rate_limited",
        "admin_reauth_required",
        "staff_new_device",
        "webhook_signature_invalid",
    ),
    "permissions": ("role_changed", "security_setting_changed", "payment_provider_changed"),
    "accounts": (
        "account_approved",
        "account_active",
        "account_deactivated",
        "account_suspended",
        "account_deleted",
    ),
    "exports": ("data_exported",),
    "support": ("support_session_started",),
}


@router.get("/security/summary", summary="Security at a glance")
def summary(access: AuditView, session: DbSession) -> dict[str, Any]:
    day = datetime.now(UTC) - timedelta(days=1)
    open_alerts = dict(
        session.execute(
            select(SecurityAlert.severity, func.count())
            .where(SecurityAlert.status == AlertStatus.OPEN)
            .group_by(SecurityAlert.severity)
        )
        .tuples()
        .all()
    )
    events = dict(
        session.execute(
            select(SecurityEvent.kind, func.count())
            .where(SecurityEvent.created_at >= day)
            .group_by(SecurityEvent.kind)
        )
        .tuples()
        .all()
    )
    return {
        "openAlerts": {k.value: v for k, v in open_alerts.items()},
        "events24h": events,
        "refused24h": sum(events.get(k, 0) for k in GROUPS["access"]),
    }


def _alert(a: SecurityAlert, email: str | None) -> dict[str, Any]:
    return {
        "id": str(a.id),
        "rule": a.rule,
        "severity": a.severity.value,
        "title": a.title,
        "details": a.details,
        "account": email,
        "count": a.count,
        "status": a.status.value,
        "firstSeen": a.first_seen.isoformat(),
        "lastSeen": a.last_seen.isoformat(),
        "reviewNote": a.review_note,
        "reviewedAt": a.reviewed_at.isoformat() if a.reviewed_at else None,
    }


@router.get("/security/alerts", summary="Suspicious activity found by the detection rules")
def alerts(
    access: AuditView,
    session: DbSession,
    status_filter: Annotated[AlertStatus, Query(alias="status")] = AlertStatus.OPEN,
) -> list[dict[str, Any]]:
    rows = session.execute(
        select(SecurityAlert, User.email)
        .outerjoin(User, User.id == SecurityAlert.user_id)
        .where(SecurityAlert.status == status_filter)
        .order_by(SecurityAlert.last_seen.desc())
        .limit(200)
    ).tuples()
    return [_alert(a, email) for a, email in rows]


class Review(RequestSchema):
    status: Literal[AlertStatus.REVIEWED, AlertStatus.DISMISSED]
    note: Annotated[PrintableText, Field(min_length=3, max_length=500)]


@router.post("/security/alerts/{alert_id}/review", summary="Mark an alert reviewed or dismissed")
def review(
    alert_id: uuid.UUID, body: Review, access: AuditView, session: DbSession
) -> dict[str, Any]:
    alert = session.get(SecurityAlert, alert_id)
    if alert is None:
        raise NotFoundError("Alert not found.")
    alert.status, alert.review_note = body.status, body.note
    alert.reviewed_by, alert.reviewed_at = access.user.id, datetime.now(UTC)
    audit(
        session,
        access.user,
        f"security_alert_{body.status.value}",
        "security_alert",
        alert.id,
        rule=alert.rule,
        note=body.note,
    )
    session.commit()
    return _alert(alert, None)


@router.get("/security/events", summary="Security events, newest first")
def events(
    access: AuditView,
    session: DbSession,
    group: Annotated[str | None, Query(max_length=20)] = None,
    severity: Severity | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> list[dict[str, Any]]:
    query = (
        select(SecurityEvent, User.email)
        .outerjoin(User, User.id == SecurityEvent.user_id)
        .order_by(SecurityEvent.created_at.desc())
        .limit(limit)
    )
    if group:
        query = query.where(SecurityEvent.kind.in_(GROUPS.get(group, ())))
    if severity:
        query = query.where(SecurityEvent.severity == severity)
    return [
        {
            "id": str(e.id),
            "kind": e.kind,
            "severity": e.severity.value,
            "account": email,
            "ip": e.ip,
            "userAgent": e.user_agent,
            "path": e.path,
            "details": e.details,
            "at": e.created_at.isoformat(),
        }
        for e, email in session.execute(query).tuples()
    ]


@router.get("/security/api-activity", summary="API requests per hour, by result and area")
def api_activity(
    access: AuditView, session: DbSession, hours: Annotated[int, Query(ge=1, le=168)] = 24
) -> dict[str, Any]:
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    since = now - timedelta(hours=hours - 1)
    rows = session.execute(
        select(ApiActivity.hour, ApiActivity.area, ApiActivity.result, ApiActivity.count).where(
            ApiActivity.hour >= since
        )
    ).tuples()
    by_hour: dict[datetime, dict[str, int]] = {}
    by_area: dict[str, dict[str, int]] = {}
    for hour, area, result, count in rows:
        slot = by_hour.setdefault(hour, {})
        slot[result] = slot.get(result, 0) + count
        totals = by_area.setdefault(area, {})
        totals[result] = totals.get(result, 0) + count
    timeline = []
    for i in range(hours):
        hour = since + timedelta(hours=i)
        counts = by_hour.get(hour, {})
        timeline.append(
            {
                "hour": hour.isoformat(),
                "ok": counts.get("2xx", 0) + counts.get("3xx", 0),
                "refused": counts.get("4xx", 0),
                "errors": counts.get("5xx", 0),
            }
        )
    busiest = sorted(by_area.items(), key=lambda item: -sum(item[1].values()))[:12]
    areas = [
        {
            "area": area,
            "total": sum(c.values()),
            "refused": c.get("4xx", 0),
            "errors": c.get("5xx", 0),
        }
        for area, c in busiest
    ]
    return {"timeline": timeline, "areas": areas}


# --- Feature flags -----------------------------------------------------------------------------


@router.get("/features", summary="Feature flags and the businesses with their own setting")
def features(access: View, session: DbSession) -> list[dict[str, Any]]:
    flags = {f.key: f.enabled for f in session.scalars(select(FeatureFlag))}
    overrides = session.execute(
        select(FeatureOverride, Business.name).join(
            Business, Business.id == FeatureOverride.business_id
        )
    ).tuples()
    by_key: dict[str, list[dict[str, Any]]] = {}
    for override, name in overrides:
        by_key.setdefault(override.key, []).append(
            {
                "businessId": str(override.business_id),
                "businessName": name,
                "enabled": override.enabled,
            }
        )
    return [
        {
            "key": key,
            "label": label,
            "description": description,
            "enabled": flags.get(key, True),
            "overrides": sorted(by_key.get(key, []), key=lambda o: str(o["businessName"])),
        }
        for key, (label, description) in service.FEATURES.items()
    ]


def _feature(key: str) -> str:
    if key not in service.FEATURES:
        raise NotFoundError("Unknown feature.")
    return key


class FlagRequest(RequestSchema):
    enabled: bool


@router.put("/features/{key}", summary="Switch a feature on or off for everyone")
def set_flag(
    key: str, body: FlagRequest, access: SettingsManage, session: DbSession
) -> dict[str, bool]:
    flag = session.get(FeatureFlag, _feature(key))
    if flag is None:
        session.add(FeatureFlag(key=key, enabled=body.enabled, updated_by=access.user.id))
    else:
        flag.enabled, flag.updated_by = body.enabled, access.user.id
    audit(session, access.user, "feature_flag_set", "feature", key, enabled=body.enabled)
    session.commit()
    return {key: body.enabled}


class OverrideRequest(RequestSchema):
    enabled: bool | None  # None: follow the global switch again


@router.put(
    "/features/{key}/businesses/{business_id}",
    summary="Switch a feature on or off for one business",
)
def set_override(
    key: str,
    business_id: uuid.UUID,
    body: OverrideRequest,
    access: SettingsManage,
    session: DbSession,
) -> dict[str, Any]:
    _feature(key)
    if session.get(Business, business_id) is None:
        raise NotFoundError("Business not found.")
    override = session.get(FeatureOverride, (key, business_id))
    if body.enabled is None:
        if override is not None:
            session.delete(override)
    elif override is None:
        session.add(FeatureOverride(key=key, business_id=business_id, enabled=body.enabled))
    else:
        override.enabled = body.enabled
    audit(
        session,
        access.user,
        "feature_override_set",
        "business",
        business_id,
        feature=key,
        enabled=body.enabled,
    )
    session.commit()
    return {"key": key, "businessId": str(business_id), "enabled": body.enabled}


@public_router.get("/features", summary="Which features this account's business has")
def my_features(access: Access, session: DbSession) -> dict[str, bool]:
    return service.features_for(session, access.business.id if access.business else None)
