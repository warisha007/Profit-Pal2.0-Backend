"""What a customer sees and does about their own subscription (/billing), and the endpoint payment
providers call (/webhooks/{provider}). Card details are entered at the provider's checkout page:
nothing in these routes accepts or returns them."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from pydantic import Field
from sqlalchemy import select

from app.api.dependencies import CurrentBusiness, DbSession, ManagedBusiness, request_context
from app.core.config import Settings
from app.core.exceptions import ConflictError, NotFoundError
from app.modules.billing import entitlements, invoice_html, service
from app.modules.billing.models import Coupon, Invoice, InvoiceStatus, PaymentMethod
from app.modules.billing.providers.base import ProviderError, ProviderNotReadyError
from app.modules.businesses.models import Business
from app.modules.businesses.service import require_profile
from app.modules.platform import billing as lifecycle
from app.modules.platform.models import (
    BillingInterval,
    Payment,
    Plan,
    Subscription,
    SubscriptionEvent,
    SubscriptionStatus,
)
from app.shared.money import format_amount
from app.shared.schemas import RequestSchema

router = APIRouter(prefix="/billing", tags=["billing"])
webhook_router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _subscription(session: DbSession, business: Business) -> Subscription | None:
    return session.scalar(select(Subscription).where(Subscription.business_id == business.id))


def _money(amount: Any, currency: str) -> str:
    return str(format_amount(amount, currency))


# --- Overview and plans ---


@router.get("", summary="My plan, renewal, payment method and usage")
def overview(request: Request, business: CurrentBusiness, session: DbSession) -> dict[str, Any]:
    sub = _subscription(session, business)
    plan = session.get(Plan, sub.plan_id) if sub else None
    method = session.scalar(
        select(PaymentMethod).where(
            PaymentMethod.business_id == business.id, PaymentMethod.is_default.is_(True)
        )
    )
    coupon = session.get(Coupon, sub.coupon_id) if sub and sub.coupon_id else None
    failed = (
        sub is not None
        and sub.payment_failed_at is not None
        and (sub.status is SubscriptionStatus.PAST_DUE)
    )
    return {
        "subscription": None
        if sub is None or plan is None
        else {
            "plan": plan.name,
            "planId": str(plan.id),
            "status": sub.status.value,
            "interval": sub.interval.value,
            "price": _money(lifecycle.price(plan, sub.interval), plan.currency)
            if sub.interval is BillingInterval.MONTHLY or plan.yearly_price is not None
            else None,
            "currency": plan.currency,
            "renewsOn": sub.current_period_end.isoformat() if sub.current_period_end else None,
            "trialEndsAt": sub.trial_ends_at.isoformat() if sub.trial_ends_at else None,
            "cancelAtPeriodEnd": sub.cancel_at_period_end,
            "cancelledAt": sub.cancelled_at.isoformat() if sub.cancelled_at else None,
            "managedByProvider": sub.provider != "manual",
            "coupon": coupon.code if coupon else None,
        },
        "paymentFailed": None
        if not failed or sub is None
        else {
            "since": sub.payment_failed_at.isoformat() if sub.payment_failed_at else None,
            "graceUntil": sub.grace_until.isoformat() if sub.grace_until else None,
        },
        "paymentMethod": None
        if method is None
        else {
            "brand": method.brand,
            "last4": method.last4,
            "expMonth": method.exp_month,
            "expYear": method.exp_year,
        },
        "onlinePayments": service.online_payments_open(session, _settings(request)),
        "entitlements": entitlements.summary(session, business),
    }


@router.get("/entitlements", summary="What this business may use, and this month's usage")
def my_entitlements(business: CurrentBusiness, session: DbSession) -> dict[str, Any]:
    return entitlements.summary(session, business)


def _plan_card(session: DbSession, plan: Plan, current: Plan | None) -> dict[str, Any]:
    features, limits = entitlements.plan_entitlements(session, plan)
    current_value = lifecycle.monthly_value(current, BillingInterval.MONTHLY) if current else 0
    value = lifecycle.monthly_value(plan, BillingInterval.MONTHLY)
    return {
        "id": str(plan.id),
        "code": plan.code,
        "name": plan.name,
        "currency": plan.currency,
        "monthlyPrice": _money(plan.monthly_price, plan.currency),
        "yearlyPrice": _money(plan.yearly_price, plan.currency)
        if plan.yearly_price is not None
        else None,
        "yearlySavings": _money(plan.monthly_price * 12 - plan.yearly_price, plan.currency)
        if plan.yearly_price is not None and plan.monthly_price * 12 > plan.yearly_price
        else None,
        "trialDays": plan.trial_days,
        "highlights": plan.features,
        "features": {
            k: {"label": entitlements.FEATURES[k], "included": v} for k, v in features.items()
        },
        "limits": {k: {"label": entitlements.LIMITS[k], "limit": v} for k, v in limits.items()},
        "isCurrent": current is not None and current.id == plan.id,
        "change": "current"
        if current is not None and current.id == plan.id
        else "upgrade"
        if value > current_value
        else "downgrade",
        "isFree": plan.code == entitlements.FREE_PLAN_CODE,
    }


@router.get("/plans", summary="The plans, for comparison")
def plans(business: CurrentBusiness, session: DbSession) -> list[dict[str, Any]]:
    ent = entitlements.resolve(session, business.id)
    current = session.scalar(select(Plan).where(Plan.code == ent.plan_code))
    rows = session.scalars(
        select(Plan)
        .where(Plan.active.is_(True), Plan.code != entitlements.FREE_PLAN_CODE)  # no free tier
        .order_by(Plan.monthly_price)
    )
    return [_plan_card(session, p, current) for p in rows]


class CouponCheck(RequestSchema):
    plan_id: uuid.UUID
    interval: BillingInterval = BillingInterval.MONTHLY
    code: Annotated[str, Field(min_length=2, max_length=40)]


@router.post("/coupons/validate", summary="What a coupon would take off")
def validate_coupon(
    body: CouponCheck, business: CurrentBusiness, session: DbSession
) -> dict[str, Any]:
    from datetime import UTC, datetime

    plan = session.get(Plan, body.plan_id)
    if plan is None:
        raise NotFoundError("Plan not found.")
    coupon = service.find_coupon(session, body.code, plan, datetime.now(UTC).date())
    amounts = service.quote(plan, body.interval, coupon)
    return {
        "code": coupon.code,
        "description": coupon.description,
        "subtotal": _money(amounts["subtotal"], plan.currency),
        "discount": _money(amounts["discount"], plan.currency),
        "total": _money(amounts["total"], plan.currency),
    }


# --- Changes ---


class CheckoutRequestBody(RequestSchema):
    plan_id: uuid.UUID
    interval: BillingInterval = BillingInterval.MONTHLY
    coupon_code: Annotated[str, Field(max_length=40)] | None = None


@router.post("/checkout", summary="Start paying for a plan at the provider's checkout page")
def checkout(
    body: CheckoutRequestBody, request: Request, business: ManagedBusiness, session: DbSession
) -> dict[str, str]:
    user = _owner(session, business)
    url = service.start_checkout(
        session, _settings(request), user, business, body.plan_id, body.interval, body.coupon_code
    )
    return {"url": url}


def _owner(session: DbSession, business: Business) -> Any:
    from app.modules.users.models import User

    owner = session.get(User, business.owner_user_id)
    if owner is None:  # pragma: no cover - a business always has its owner
        raise NotFoundError("Account not found.")
    return owner


class ChangePlanBody(RequestSchema):
    plan_id: uuid.UUID
    interval: BillingInterval


@router.post("/change-plan", summary="Upgrade or downgrade; the plan's features change at once")
def change_plan(
    body: ChangePlanBody, request: Request, business: ManagedBusiness, session: DbSession
) -> dict[str, Any]:
    sub = _subscription(session, business)
    if sub is None or sub.status is SubscriptionStatus.CANCELLED:
        raise ConflictError("Choose a plan to pay for it first.", code="use_checkout")
    plan = session.get(Plan, body.plan_id)
    if plan is None or not plan.active:
        raise NotFoundError("This plan isn't available.")
    if sub.provider != "manual":
        provider = service.provider_for(_settings(request), sub.provider)
        try:
            if sub.provider_subscription_id:
                provider.change_plan(sub.provider_subscription_id, plan, body.interval)
        except (ProviderNotReadyError, ProviderError) as exc:
            raise ConflictError(str(exc), code="provider_error") from None
    lifecycle.change_plan(
        session,
        _owner(session, business),
        sub,
        body.plan_id,
        body.interval,
        "Changed by the customer",
    )
    return {"entitlements": entitlements.summary(session, business)}


@router.post("/cancel", summary="Cancel at the end of the paid period")
def cancel(request: Request, business: ManagedBusiness, session: DbSession) -> dict[str, str]:
    sub = _subscription(session, business)
    if sub is None or sub.status is SubscriptionStatus.CANCELLED:
        raise ConflictError("There's no subscription to cancel.", code="nothing_to_cancel")
    if sub.provider != "manual" and sub.provider_subscription_id:
        try:
            service.provider_for(_settings(request), sub.provider).cancel(
                sub.provider_subscription_id, immediately=False
            )
        except (ProviderNotReadyError, ProviderError) as exc:
            raise ConflictError(str(exc), code="provider_error") from None
    lifecycle.cancel(
        session, _owner(session, business), sub, "Cancelled by the customer", at_period_end=True
    )
    return {"status": "cancel_scheduled" if sub.cancel_at_period_end else "cancelled"}


@router.post("/resume", summary="Undo a scheduled cancellation")
def resume(business: ManagedBusiness, session: DbSession) -> dict[str, str]:
    sub = _subscription(session, business)
    if sub is None:
        raise ConflictError("There's no subscription.", code="nothing_to_resume")
    if sub.provider != "manual":
        raise ConflictError("To undo a cancellation, contact support.", code="provider_not_ready")
    from datetime import UTC, datetime

    lifecycle.resume(session, _owner(session, business), sub, datetime.now(UTC).date())
    return {"status": sub.status.value}


@router.post("/payment-method/update", summary="A link to change the payment method")
def update_payment_method(
    request: Request, business: ManagedBusiness, session: DbSession
) -> dict[str, str]:
    sub = _subscription(session, business)
    if sub is None or sub.provider == "manual" or not sub.provider_subscription_id:
        raise ConflictError("There's no card on file to change.", code="no_payment_method")
    try:
        url = service.provider_for(_settings(request), sub.provider).payment_method_url(
            sub.provider_subscription_id
        )
    except (ProviderNotReadyError, ProviderError) as exc:
        raise ConflictError(str(exc), code="provider_error") from None
    return {"url": url}


# --- History ---


@router.get("/payments", summary="My payment history")
def payments(business: CurrentBusiness, session: DbSession) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(Payment)
        .where(Payment.business_id == business.id)
        .order_by(Payment.paid_on.desc())
        .limit(200)
    )
    return [
        {
            "id": str(p.id),
            "paidOn": p.paid_on.isoformat(),
            "amount": _money(p.amount, p.currency),
            "currency": p.currency,
            "status": p.status.value,
            "method": p.method,
            "refunded": _money(p.refunded_amount, p.currency) if p.refunded_amount else None,
            "failureReason": p.failure_reason,
            "invoiceId": str(p.invoice_id) if p.invoice_id else None,
        }
        for p in rows
    ]


def _invoice(i: Invoice) -> dict[str, Any]:
    return {
        "id": str(i.id),
        "number": i.number,
        "status": i.status.value,
        "issuedOn": i.issued_on.isoformat(),
        "dueOn": i.due_on.isoformat() if i.due_on else None,
        "total": _money(i.total, i.currency),
        "currency": i.currency,
        "periodStart": i.period_start.isoformat() if i.period_start else None,
        "periodEnd": i.period_end.isoformat() if i.period_end else None,
    }


@router.get("/invoices", summary="My invoices")
def invoices(business: CurrentBusiness, session: DbSession) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(Invoice)
        .where(Invoice.business_id == business.id, Invoice.status != InvoiceStatus.VOID)
        .order_by(Invoice.issued_on.desc(), Invoice.number.desc())
        .limit(200)
    )
    return [_invoice(i) for i in rows]


def _own_invoice(session: DbSession, business: Business, invoice_id: uuid.UUID) -> Invoice:
    invoice = session.get(Invoice, invoice_id)
    if invoice is None or invoice.business_id != business.id:
        raise NotFoundError("Invoice not found.")
    return invoice


@router.get(
    "/invoices/{invoice_id}/download",
    response_class=Response,
    summary="An invoice to keep or print",
)
def download_invoice(
    invoice_id: uuid.UUID, business: CurrentBusiness, session: DbSession
) -> Response:
    invoice = _own_invoice(session, business, invoice_id)
    document = invoice_html.render(invoice, business.name, require_profile(business).country_code)
    return Response(
        content=document,
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="invoice-{invoice.number}.html"'},
    )


@router.post(
    "/invoices/{invoice_id}/pay", summary="Pay an open invoice at the provider's checkout page"
)
def pay_invoice(
    invoice_id: uuid.UUID, request: Request, business: ManagedBusiness, session: DbSession
) -> dict[str, str]:
    invoice = _own_invoice(session, business, invoice_id)
    sub = session.get(Subscription, invoice.subscription_id) if invoice.subscription_id else None
    if invoice.status is not InvoiceStatus.OPEN or sub is None:
        raise ConflictError("This invoice can't be paid online.", code="invoice_not_open")
    url = service.start_checkout(
        session,
        _settings(request),
        _owner(session, business),
        business,
        sub.plan_id,
        sub.interval,
        invoice.coupon_code,
        invoice=invoice,
    )
    return {"url": url}


@router.get("/history", summary="Changes to my subscription")
def history(business: CurrentBusiness, session: DbSession) -> list[dict[str, Any]]:
    sub = _subscription(session, business)
    if sub is None:
        return []
    events = session.scalars(
        select(SubscriptionEvent)
        .where(SubscriptionEvent.subscription_id == sub.id)
        .order_by(SubscriptionEvent.created_at.desc())
        .limit(100)
    )
    return [
        {"action": e.action, "at": e.created_at.isoformat(), "toStatus": e.to_status}
        for e in events
    ]


# --- Provider webhooks ---


@webhook_router.post("/{provider}", summary="Where a payment provider reports what happened")
async def webhook(provider: str, request: Request, response: Response) -> dict[str, str]:
    body = await request.body()  # the raw bytes: the signature covers exactly these
    context = request_context(request)
    code, result = await run_in_threadpool(
        service.handle_webhook,
        request.app.state.session_factory,
        _settings(request),
        provider,
        dict(request.headers),
        body,
        context.ip,
    )
    response.status_code = code
    return result


__all__ = ["router", "status", "webhook_router"]
