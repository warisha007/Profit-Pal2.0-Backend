"""Staff tools for billing: what each plan includes, provider prices, coupons, which payment
providers are switched on, invoices, and the webhook inbox. Behind the admin guard."""

import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, status
from pydantic import Field
from sqlalchemy import func, select

from app.api.dependencies import DbSession, require_permission
from app.core.config import Settings
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.modules.access.permissions import Permission
from app.modules.access.service import AccessContext
from app.modules.billing import entitlements, service
from app.modules.billing.models import (
    ComplimentaryAccess,
    Coupon,
    CouponDuration,
    Invoice,
    PaymentProvider,
    PlanFeature,
    WebhookEvent,
    WebhookStatus,
)
from app.modules.businesses.models import Business
from app.modules.platform.guard import admin_guard
from app.modules.platform.models import Plan
from app.modules.platform.service import audit
from app.modules.security import service as security
from app.modules.security.models import Severity
from app.modules.users.models import User
from app.shared.money import AmountInput, check_amount, format_amount
from app.shared.schemas import RequestSchema
from app.shared.text import PrintableText

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(admin_guard)])

BillingView = Annotated[AccessContext, require_permission(Permission.BILLING_VIEW)]
BillingManage = Annotated[AccessContext, require_permission(Permission.BILLING_MANAGE)]
SettingsManage = Annotated[AccessContext, require_permission(Permission.SETTINGS_MANAGE)]

PROVIDER_LABELS = {
    "sandbox": "Sandbox (testing only)",
    "polar": "Polar (cards, worldwide)",
    "paddle": "Paddle (cards, worldwide)",
}


# --- What each plan includes ---


def _plan(session: DbSession, plan_id: uuid.UUID) -> Plan:
    plan = session.get(Plan, plan_id)
    if plan is None:
        raise NotFoundError("Plan not found.")
    return plan


@router.get("/plans/{plan_id}/entitlements", summary="What a plan includes")
def plan_entitlements(
    plan_id: uuid.UUID, access: BillingView, session: DbSession
) -> dict[str, Any]:
    plan = _plan(session, plan_id)
    rows = {
        r.key: r for r in session.scalars(select(PlanFeature).where(PlanFeature.plan_id == plan.id))
    }
    return {
        "features": [
            {"key": k, "label": label, "enabled": bool(rows[k].enabled) if k in rows else False}
            for k, label in entitlements.FEATURES.items()
        ],
        "limits": [
            {
                "key": k,
                "label": label,
                "included": bool(rows[k].enabled) if k in rows else False,
                "limit": rows[k].limit if k in rows else 0,
            }
            for k, label in entitlements.LIMITS.items()
        ],
        "providerPrices": plan.provider_prices,
    }


class EntitlementsBody(RequestSchema):
    features: dict[str, bool]
    limits: dict[str, Annotated[int, Field(ge=0, le=1_000_000)] | None]  # None: unlimited
    provider_prices: dict[str, dict[str, Annotated[str, Field(max_length=120)]]] | None = None


@router.put("/plans/{plan_id}/entitlements", summary="Set what a plan includes")
def set_plan_entitlements(
    plan_id: uuid.UUID, body: EntitlementsBody, access: BillingManage, session: DbSession
) -> dict[str, str]:
    plan = _plan(session, plan_id)
    if set(body.features) - set(entitlements.FEATURES) or set(body.limits) - set(
        entitlements.LIMITS
    ):
        raise UnprocessableError("Unknown feature or allowance.")
    wanted: dict[str, tuple[bool, int | None]] = {
        **{k: (v, None) for k, v in body.features.items()},
        **{k: (True, v) for k, v in body.limits.items()},
    }
    existing = {
        r.key: r for r in session.scalars(select(PlanFeature).where(PlanFeature.plan_id == plan.id))
    }
    for key, (enabled, limit) in wanted.items():
        row = existing.get(key)
        if row is None:
            session.add(PlanFeature(plan_id=plan.id, key=key, enabled=enabled, limit=limit))
        else:
            row.enabled, row.limit = enabled, limit
    if body.provider_prices is not None:
        plan.provider_prices = body.provider_prices
    # Entitlements follow the plan at once: everyone on it sees the change on their next request.
    audit(session, access.user, "plan_entitlements_set", "plan", plan.id, code=plan.code)
    session.commit()
    return {"status": "saved"}


# --- Coupons ---


def _coupon(c: Coupon) -> dict[str, Any]:
    return {
        "id": str(c.id),
        "code": c.code,
        "description": c.description,
        "percentOff": f"{Decimal(c.percent_off):f}".rstrip("0").rstrip(".")
        if c.percent_off is not None
        else None,
        "amountOff": format_amount(c.amount_off, c.currency or "PKR")
        if c.amount_off is not None
        else None,
        "currency": c.currency,
        "duration": c.duration.value,
        "durationMonths": c.duration_months,
        "maxRedemptions": c.max_redemptions,
        "redeemed": c.redeemed,
        "validUntil": c.valid_until.isoformat() if c.valid_until else None,
        "planCodes": c.plan_codes,
        "providerIds": c.provider_ids,
        "active": c.active,
    }


@router.get("/coupons", summary="Coupons")
def coupons(access: BillingView, session: DbSession) -> list[dict[str, Any]]:
    return [_coupon(c) for c in session.scalars(select(Coupon).order_by(Coupon.created_at.desc()))]


class CouponBody(RequestSchema):
    code: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{3,40}$")]
    description: Annotated[PrintableText, Field(max_length=200)] | None = None
    percent_off: Annotated[int, Field(gt=0, le=100)] | None = None
    amount_off: AmountInput | None = Field(default=None, gt=0)
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None = None
    duration: CouponDuration = CouponDuration.ONCE
    duration_months: Annotated[int, Field(ge=1, le=36)] | None = None
    max_redemptions: Annotated[int, Field(ge=1)] | None = None
    valid_until: date | None = None
    plan_codes: list[Annotated[str, Field(max_length=40)]] = Field(
        default_factory=list, max_length=20
    )
    provider_ids: dict[str, Annotated[str, Field(max_length=120)]] = Field(default_factory=dict)


@router.post("/coupons", status_code=status.HTTP_201_CREATED, summary="Add a coupon")
def create_coupon(body: CouponBody, access: BillingManage, session: DbSession) -> dict[str, Any]:
    if (body.percent_off is None) == (body.amount_off is None):
        raise UnprocessableError("Give either a percentage or an amount off.")
    if body.amount_off is not None:
        if not body.currency:
            raise UnprocessableError("An amount off needs a currency.")
        check_amount(body.amount_off, body.currency, "amountOff")
    if body.duration is CouponDuration.REPEATING and not body.duration_months:
        raise UnprocessableError("A repeating coupon needs a number of months.")
    code = body.code.upper()
    if session.scalar(select(Coupon.id).where(Coupon.code == code)):
        raise ConflictError("A coupon with this code exists.", code="coupon_exists")
    coupon = Coupon(
        code=code,
        description=body.description,
        percent_off=body.percent_off,
        amount_off=body.amount_off,
        currency=body.currency,
        duration=body.duration,
        duration_months=body.duration_months,
        max_redemptions=body.max_redemptions,
        valid_until=body.valid_until,
        plan_codes=body.plan_codes,
        provider_ids=body.provider_ids,
    )
    session.add(coupon)
    session.flush()
    audit(session, access.user, "coupon_created", "coupon", coupon.id, code=code)
    session.commit()
    return _coupon(coupon)


class ActiveBody(RequestSchema):
    active: bool


@router.put("/coupons/{coupon_id}/active", summary="Switch a coupon on or off")
def set_coupon_active(
    coupon_id: uuid.UUID, body: ActiveBody, access: BillingManage, session: DbSession
) -> dict[str, Any]:
    coupon = session.get(Coupon, coupon_id)
    if coupon is None:
        raise NotFoundError("Coupon not found.")
    coupon.active = body.active
    audit(session, access.user, "coupon_active_set", "coupon", coupon.id, active=body.active)
    session.commit()
    return _coupon(coupon)


# --- Admins: people who use ProfitPal free, chosen by the super admin ---


class ComplimentaryBody(RequestSchema):
    email: Annotated[str, Field(min_length=3, max_length=320)]
    note: Annotated[str, Field(max_length=200)] | None = None


def _complimentary(row: ComplimentaryAccess, user: User | None) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "email": row.email,
        "note": row.note,
        "grantedAt": row.created_at.isoformat(),
        "name": user.display_name if user else None,
        "signedUp": user is not None,
        "emailVerified": bool(user and user.email_verified),
    }


@router.get("/complimentary", summary="People who use ProfitPal free after the trial")
def list_complimentary(access: BillingView, session: DbSession) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(ComplimentaryAccess).order_by(ComplimentaryAccess.created_at.desc())
    ).all()
    users = {
        u.email.lower(): u
        for u in session.scalars(
            select(User).where(func.lower(User.email).in_([r.email.lower() for r in rows]))
        )
    }
    return [_complimentary(row, users.get(row.email.lower())) for row in rows]


@router.post("/complimentary", status_code=status.HTTP_201_CREATED, summary="Give someone free use")
def add_complimentary(
    body: ComplimentaryBody, access: SettingsManage, session: DbSession
) -> dict[str, Any]:
    email = body.email.strip().lower()
    if "@" not in email or " " in email:
        raise UnprocessableError("Enter a valid email address.")
    existing = session.scalar(
        select(ComplimentaryAccess).where(func.lower(ComplimentaryAccess.email) == email)
    )
    if existing is not None:
        raise ConflictError("This person already has free use.", code="complimentary_exists")
    row = ComplimentaryAccess(
        email=email, note=(body.note or "").strip() or None, granted_by=access.user.id
    )
    session.add(row)
    session.flush()
    audit(session, access.user, "complimentary_granted", "complimentary", row.id, email=email)
    session.commit()
    user = session.scalar(select(User).where(func.lower(User.email) == email))
    return _complimentary(row, user)


@router.delete(
    "/complimentary/{row_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="End someone's free use",
)
def remove_complimentary(row_id: uuid.UUID, access: SettingsManage, session: DbSession) -> None:
    row = session.get(ComplimentaryAccess, row_id)
    if row is None:
        raise NotFoundError("Not found.")
    audit(session, access.user, "complimentary_removed", "complimentary", row.id, email=row.email)
    session.delete(row)
    session.commit()


# --- Payment providers ---


@router.get("/payment-providers", summary="Payment providers and whether they're ready")
def payment_providers(
    request: Request, access: BillingView, session: DbSession
) -> list[dict[str, Any]]:
    settings = request.app.state.settings
    return [
        {
            "code": code,
            "label": PROVIDER_LABELS[code],
            "configured": provider.configured(),
            "enabled": service.provider_enabled(session, code),
            "webhookPath": f"/api/v1/webhooks/{code}",
            "environment": _provider_environment(settings, code),
            "keys": _provider_keys(settings, code),
        }
        for code, provider in service.providers(settings).items()
    ]


def _provider_environment(settings: Settings, code: str) -> str | None:
    return {"polar": settings.polar_environment, "paddle": settings.paddle_environment}.get(code)


def _provider_keys(settings: Settings, code: str) -> list[dict[str, Any]]:
    """Which server keys are set (names only: a key's value is never shown)."""
    keys = {
        "polar": {
            "POLAR_ACCESS_TOKEN": settings.polar_access_token,
            "POLAR_WEBHOOK_SECRET": settings.polar_webhook_secret,
        },
        "paddle": {
            "PADDLE_API_KEY": settings.paddle_api_key,
            "PADDLE_WEBHOOK_SECRET": settings.paddle_webhook_secret,
        },
    }.get(code, {})
    return [{"name": name, "set": value is not None} for name, value in keys.items()]


@router.put("/payment-providers/{code}", summary="Switch a payment provider on or off")
def set_payment_provider(
    code: str, body: ActiveBody, request: Request, access: SettingsManage, session: DbSession
) -> dict[str, Any]:
    provider = service.provider_for(request.app.state.settings, code)
    if body.active and not provider.configured():
        raise ConflictError(
            "This provider's keys aren't set on the server yet.", code="provider_not_configured"
        )
    row = session.get(PaymentProvider, code)
    if row is None:
        row = PaymentProvider(code=code, enabled=body.active)
        session.add(row)
    row.enabled, row.updated_by = body.active, access.user.id
    audit(session, access.user, "payment_provider_set", "provider", code, enabled=body.active)
    security.record(
        session,
        "payment_provider_changed",
        Severity.WARNING,
        user=access.user,
        commit=False,
        provider=code,
        enabled=body.active,
    )
    session.commit()
    return {"code": code, "enabled": body.active}


# --- Invoices and the webhook inbox ---


@router.get("/invoices", summary="Invoices")
def invoices(access: BillingView, session: DbSession) -> list[dict[str, Any]]:
    rows = session.execute(
        select(Invoice, Business.name)
        .join(Business, Business.id == Invoice.business_id)
        .order_by(Invoice.issued_on.desc(), Invoice.number.desc())
        .limit(300)
    ).tuples()
    return [
        {
            "id": str(i.id),
            "number": i.number,
            "businessName": name,
            "status": i.status.value,
            "issuedOn": i.issued_on.isoformat(),
            "total": format_amount(i.total, i.currency),
            "currency": i.currency,
        }
        for i, name in rows
    ]


@router.get("/webhooks", summary="Webhooks received from payment providers")
def webhooks(
    access: BillingView, session: DbSession, status_filter: WebhookStatus | None = None
) -> dict[str, Any]:
    query = select(WebhookEvent).order_by(WebhookEvent.received_at.desc()).limit(100)
    if status_filter:
        query = query.where(WebhookEvent.status == status_filter)
    counts = dict(
        session.execute(select(WebhookEvent.status, func.count()).group_by(WebhookEvent.status))
        .tuples()
        .all()
    )
    return {
        "counts": {k.value: v for k, v in counts.items()},
        "items": [
            {
                "id": str(w.id),
                "provider": w.provider,
                "eventId": w.event_id,
                "type": w.type,
                "status": w.status.value,
                "attempts": w.attempts,
                "error": w.error,
                "receivedAt": w.received_at.isoformat(),
                "nextRetryAt": w.next_retry_at.isoformat() if w.next_retry_at else None,
            }
            for w in session.scalars(query)
        ],
    }


@router.post("/webhooks/retry", summary="Retry every failed webhook that is due")
def retry_webhooks(request: Request, access: BillingManage, session: DbSession) -> dict[str, int]:
    worked = service.retry_failed(session, request.app.state.settings)
    audit(session, access.user, "webhooks_retried", "webhook", None, worked=worked)
    session.commit()
    return {"processed": worked}


@router.post("/webhooks/{webhook_id}/retry", summary="Retry one webhook now")
def retry_webhook(
    webhook_id: uuid.UUID, request: Request, access: BillingManage, session: DbSession
) -> dict[str, int]:
    if session.get(WebhookEvent, webhook_id) is None:
        raise NotFoundError("Webhook not found.")
    worked = service.retry_failed(session, request.app.state.settings, only=webhook_id)
    audit(session, access.user, "webhook_retried", "webhook", webhook_id, worked=worked)
    session.commit()
    return {"processed": worked}
