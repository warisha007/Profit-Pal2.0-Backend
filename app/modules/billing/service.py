"""Billing use cases: coupons, checkout, webhook processing, invoices and renewals.

Webhook rules (acceptance criteria):
- The signature is checked on the raw body before anything is stored or read.
- Each event is stored once (unique provider + event id). A repeated event is acknowledged and
  never processed again; a payment's provider id is also unique, so even a repeat under a new
  event id can't create a second payment.
- A failure while processing is stored with its error and retried (up to MAX_ATTEMPTS) without
  losing the event; the provider also retries, because we answer with an error.
"""

import logging
import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.modules.billing.models import (
    Coupon,
    CouponDuration,
    Invoice,
    InvoiceStatus,
    PaymentMethod,
    PaymentProvider,
    SubscriptionItem,
    WebhookEvent,
    WebhookStatus,
)
from app.modules.billing.providers.adapters import build_providers
from app.modules.billing.providers.base import (
    BillingProvider,
    CheckoutRequest,
    InvalidSignatureError,
    NormalizedEvent,
    ProviderError,
    ProviderNotReadyError,
)
from app.modules.businesses.models import Business
from app.modules.platform import billing as lifecycle
from app.modules.platform.models import (
    BillingInterval,
    Payment,
    PaymentStatus,
    Plan,
    Subscription,
    SubscriptionStatus,
)
from app.modules.platform.service import setting
from app.modules.security import service as security
from app.modules.security.models import Severity
from app.modules.users.models import User

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
RETRY_AFTER = (1, 5, 30, 120, 720)  # minutes, by attempt
RENEWAL_NOTICE_DAYS = 7


class UnmatchedEventError(Exception):
    """A verified event that can't be tied to a business or plan."""


# --- Providers ---


def providers(settings: Settings) -> dict[str, BillingProvider]:
    return build_providers(settings)


def provider_for(settings: Settings, code: str) -> BillingProvider:
    provider = providers(settings).get(code)
    if provider is None:
        raise NotFoundError("Unknown payment provider.")
    return provider


def provider_enabled(session: Session, code: str) -> bool:
    row = session.get(PaymentProvider, code)
    return row is not None and row.enabled


def online_payments_open(session: Session, settings: Settings) -> bool:
    """Online payments are on (platform switch) and at least one provider is ready."""
    return bool(setting(session, "online_payments_enabled")) and any(
        p.configured() and provider_enabled(session, code)
        for code, p in providers(settings).items()
    )


def _with_param(url: str, key: str, value: str) -> str:
    """The return address with one more query parameter, so Billing can show the receipt."""
    return f"{url}{'&' if '?' in url else '?'}{key}={value}"


def choose_provider(
    session: Session, settings: Settings, plan: Plan, requested: str | None
) -> BillingProvider:
    if not setting(session, "online_payments_enabled"):
        raise ConflictError(
            "Online payments aren't open yet. Contact support to change your plan.",
            code="online_payments_off",
        )
    order = [requested] if requested else ["polar", "paddle", "sandbox"]
    for code in order:
        provider = providers(settings).get(code or "")
        if provider and provider.configured() and provider_enabled(session, provider.code):
            return provider
    raise ConflictError(
        "No payment provider is available right now. Contact support.", code="no_provider"
    )


# --- Coupons ---


def find_coupon(session: Session, code: str, plan: Plan, today: date) -> Coupon:
    coupon = session.scalar(select(Coupon).where(Coupon.code == code.strip().upper()))
    problem = None
    if coupon is None or not coupon.active:
        problem = "This coupon code isn't valid."
    elif coupon.valid_until is not None and coupon.valid_until < today:
        problem = "This coupon has expired."
    elif coupon.max_redemptions is not None and coupon.redeemed >= coupon.max_redemptions:
        problem = "This coupon has been used up."
    elif coupon.plan_codes and plan.code not in coupon.plan_codes:
        problem = "This coupon doesn't apply to this plan."
    elif coupon.amount_off is not None and coupon.currency != plan.currency:
        problem = "This coupon is in a different currency."
    if problem or coupon is None:
        raise UnprocessableError(problem or "This coupon code isn't valid.", code="coupon_invalid")
    return coupon


def discount(coupon: Coupon | None, price: Decimal) -> Decimal:
    if coupon is None:
        return Decimal(0)
    off = price * coupon.percent_off / 100 if coupon.percent_off is not None else coupon.amount_off
    return min(price, (off or Decimal(0)).quantize(Decimal("0.01")))


def quote(plan: Plan, interval: BillingInterval, coupon: Coupon | None) -> dict[str, Decimal]:
    subtotal = lifecycle.price(plan, interval)
    off = discount(coupon, subtotal)
    return {"subtotal": subtotal, "discount": off, "total": subtotal - off}


# --- Checkout ---


def start_checkout(
    session: Session,
    settings: Settings,
    user: User,
    business: Business,
    plan_id: uuid.UUID,
    interval: BillingInterval,
    coupon_code: str | None,
    requested_provider: str | None = None,
    invoice: Invoice | None = None,
) -> str:
    plan = session.get(Plan, plan_id)
    if plan is None or not plan.active:
        raise NotFoundError("This plan isn't available.")
    provider = choose_provider(session, settings, plan, requested_provider)
    coupon = (
        find_coupon(session, coupon_code, plan, datetime.now(UTC).date()) if coupon_code else None
    )
    amounts = quote(plan, interval, coupon)
    try:
        return provider.create_checkout(
            CheckoutRequest(
                business_id=business.id,
                plan=plan,
                interval=interval,
                email=user.email,
                amount=amounts["total"],
                return_url=_with_param(settings.billing_return_url, "checkout", "success"),
                coupon_id=coupon.id if coupon else None,
                coupon_provider_id=(coupon.provider_ids or {}).get(provider.code)
                if coupon
                else None,
                invoice_id=invoice.id if invoice else None,
            )
        )
    except ProviderNotReadyError as exc:
        raise ConflictError(str(exc), code="provider_not_ready") from None
    except ProviderError as exc:
        raise ConflictError(str(exc), code="provider_error") from None


# --- Webhooks ---


_CARD_FIELDS = {"number", "card_number", "cardnumber", "pan", "cvv", "cvc", "security_code"}


def scrub(value: Any) -> Any:
    """Removes anything that looks like raw card data before an event is stored. Providers don't
    send it; this is the guarantee that ProfitPal never keeps it even if one did."""
    if isinstance(value, dict):
        return {
            k: "[removed]" if str(k).lower() in _CARD_FIELDS else scrub(v) for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


def handle_webhook(
    session_factory: sessionmaker[Session],
    settings: Settings,
    provider_code: str,
    headers: Mapping[str, str],
    body: bytes,
    ip: str | None,
) -> tuple[int, dict[str, str]]:
    """Verifies, stores and processes one webhook. Returns the HTTP status and a small body."""
    import json

    provider = providers(settings).get(provider_code)
    if provider is None or not provider.configured():
        return 404, {"status": "unknown provider"}
    with session_factory() as session:
        try:
            provider.verify(headers, body)
        except InvalidSignatureError:
            security.record(
                session,
                "webhook_signature_invalid",
                Severity.WARNING,
                context=security.Context(ip=ip, path=f"/webhooks/{provider_code}"),
                provider=provider_code,
            )
            return 401, {"status": "invalid signature"}
        try:
            payload = json.loads(body)
            event = provider.parse(payload)
        except ValueError, KeyError, TypeError, AttributeError:
            return 400, {"status": "unreadable event"}
        stored = session.execute(
            insert(WebhookEvent)
            .values(
                provider=provider_code,
                event_id=event.event_id,
                type=event.kind,
                payload=scrub(payload),
                status=WebhookStatus.RECEIVED,
            )
            .on_conflict_do_nothing(index_elements=["provider", "event_id"])
            .returning(WebhookEvent.id)
        ).scalar_one_or_none()
        row = (
            session.get(WebhookEvent, stored)
            if stored
            else session.scalar(
                select(WebhookEvent).where(
                    WebhookEvent.provider == provider_code, WebhookEvent.event_id == event.event_id
                )
            )
        )
        if row is None:  # pragma: no cover - the insert and the lookup disagree
            return 500, {"status": "not stored"}
        session.commit()
        if row.status in {WebhookStatus.PROCESSED, WebhookStatus.IGNORED}:
            return 200, {"status": "duplicate"}  # already handled: never twice
        ok = process_stored(session, row, event)
        return (200, {"status": "processed"}) if ok else (500, {"status": "will retry"})


def process_stored(session: Session, row: WebhookEvent, event: NormalizedEvent) -> bool:
    """Applies a stored event. On failure the event stays stored, with its error, for a retry."""
    attempts = row.attempts + 1
    try:
        row.attempts = attempts
        with session.begin_nested():
            if event.kind == "ignored":
                row.status = WebhookStatus.IGNORED
            else:
                apply_event(session, row.provider, event)
                row.status = WebhookStatus.PROCESSED
        row.error, row.next_retry_at = None, None
        row.processed_at = datetime.now(UTC)
        session.commit()
    except Exception as exc:
        session.rollback()
        logger.exception("webhook processing failed")
        row = session.get(WebhookEvent, row.id) or row
        row.attempts, row.status, row.error = attempts, WebhookStatus.FAILED, str(exc)[:500]
        row.next_retry_at = (
            datetime.now(UTC) + timedelta(minutes=RETRY_AFTER[min(attempts, len(RETRY_AFTER)) - 1])
            if attempts < MAX_ATTEMPTS
            else None
        )
        session.commit()
        return False
    return True


def retry_failed(session: Session, settings: Settings, only: uuid.UUID | None = None) -> int:
    """Processes failed events whose time has come (or one, on request). Returns how many worked."""
    query = select(WebhookEvent).where(WebhookEvent.status == WebhookStatus.FAILED)
    if only is not None:
        query = query.where(WebhookEvent.id == only)
    else:
        query = query.where(
            WebhookEvent.attempts < MAX_ATTEMPTS, WebhookEvent.next_retry_at <= datetime.now(UTC)
        )
    worked = 0
    for row in list(session.scalars(query.limit(100))):
        provider = providers(settings).get(row.provider)
        if provider is None:
            continue
        try:
            event = provider.parse(row.payload)
        except ValueError, KeyError, TypeError, AttributeError:
            continue
        worked += process_stored(session, row, event)
    return worked


# --- Applying events ---


def _subscription_of(session: Session, ev: NormalizedEvent) -> Subscription | None:
    if ev.provider_subscription_id:
        sub = session.scalar(
            select(Subscription).where(
                Subscription.provider_subscription_id == ev.provider_subscription_id
            )
        )
        if sub is not None:
            return sub
    if ev.business_id:
        return session.scalar(
            select(Subscription).where(Subscription.business_id == ev.business_id)
        )
    return None


def _business_id(session: Session, ev: NormalizedEvent) -> uuid.UUID | None:
    if ev.business_id:
        return ev.business_id
    sub = _subscription_of(session, ev)
    return sub.business_id if sub else None


def apply_event(session: Session, provider: str, ev: NormalizedEvent) -> None:
    handlers = {
        "payment_succeeded": _payment_succeeded,
        "payment_failed": _payment_failed,
        "payment_refunded": _payment_refunded,
        "subscription_canceled": _subscription_canceled,
    }
    handlers[ev.kind](session, provider, ev)


def _existing_payment(session: Session, provider: str, payment_id: str | None) -> Payment | None:
    if not payment_id:
        return None
    return session.scalar(
        select(Payment).where(
            Payment.provider == provider, Payment.provider_payment_id == payment_id
        )
    )


def _payment_succeeded(session: Session, provider: str, ev: NormalizedEvent) -> None:
    if not ev.provider_payment_id or ev.amount is None or not ev.currency:
        raise UnmatchedEventError("The payment event has no payment id, amount or currency.")
    payment = _existing_payment(session, provider, ev.provider_payment_id)
    if payment is not None and payment.status not in {PaymentStatus.FAILED, PaymentStatus.PENDING}:
        return  # the same payment again: nothing to do
    business_id = _business_id(session, ev)
    if business_id is None:
        raise UnmatchedEventError("The payment can't be tied to a business.")
    sub = _subscription_of(session, ev)
    plan = (
        session.get(Plan, ev.plan_id)
        if ev.plan_id
        else (session.get(Plan, sub.plan_id) if sub else None)
    )
    if plan is None:
        raise UnmatchedEventError("The payment can't be tied to a plan.")
    interval = ev.interval or (sub.interval if sub else BillingInterval.MONTHLY)
    today = ev.occurred_at.astimezone(UTC).date()

    if sub is None:
        sub = Subscription(
            business_id=business_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE
        )
        session.add(sub)
    before = sub.status
    # An active subscription extends from where it ends; anything else starts today.
    base = (
        sub.current_period_end
        if before is SubscriptionStatus.ACTIVE and sub.current_period_end
        else today
    )
    sub.plan_id, sub.interval = plan.id, interval
    sub.status, sub.trial_ends_at = SubscriptionStatus.ACTIVE, None
    sub.cancel_at_period_end, sub.cancelled_at = False, None
    sub.grace_until, sub.payment_failed_at = None, None
    sub.current_period_end = ev.period_end or lifecycle.add_period(max(base, today), interval)
    sub.provider = provider
    if ev.provider_subscription_id:
        sub.provider_subscription_id = ev.provider_subscription_id
    _apply_coupon(session, sub, ev, renewal=before is SubscriptionStatus.ACTIVE)
    session.flush()

    if payment is None:
        payment = Payment(
            business_id=business_id, provider=provider, provider_payment_id=ev.provider_payment_id
        )
        session.add(payment)
    payment.subscription_id, payment.amount, payment.currency = sub.id, ev.amount, ev.currency
    payment.status, payment.method = PaymentStatus.PAID, f"{provider} online"
    payment.reference, payment.paid_on = ev.provider_payment_id, today
    payment.failure_reason = None
    session.flush()
    invoice = _settle_invoice(session, sub, plan, interval, payment, ev, today)
    payment.invoice_id = invoice.id
    if ev.payment_method:
        _save_payment_method(session, business_id, provider, ev.payment_method)
    if not _has_item(session, sub, plan.code):
        session.add(
            SubscriptionItem(
                subscription_id=sub.id,
                kind="plan",
                code=plan.code,
                description=plan.name,
                quantity=1,
                unit_amount=lifecycle.price(plan, interval),
                currency=plan.currency,
            )
        )
    lifecycle.record_event(
        session,
        sub,
        "renewed" if before is SubscriptionStatus.ACTIVE else "started",
        None,
        from_status=before,
        provider=provider,
        amount=str(ev.amount),
        payment=ev.provider_payment_id,
    )


def _has_item(session: Session, sub: Subscription, code: str) -> bool:
    return (
        session.scalar(
            select(SubscriptionItem.id).where(
                SubscriptionItem.subscription_id == sub.id, SubscriptionItem.code == code
            )
        )
        is not None
    )


def _apply_coupon(session: Session, sub: Subscription, ev: NormalizedEvent, renewal: bool) -> None:
    """`coupon_months_left` counts the renewals still discounted (None with a coupon: forever)."""
    if ev.coupon_id is not None and sub.coupon_id != ev.coupon_id:
        coupon = session.get(Coupon, ev.coupon_id)
        if coupon is None:
            return
        coupon.redeemed += 1
        sub.coupon_id = coupon.id
        sub.coupon_months_left = {
            CouponDuration.ONCE: 0,
            CouponDuration.REPEATING: max(0, (coupon.duration_months or 1) - 1),
            CouponDuration.FOREVER: None,
        }[coupon.duration]
    elif renewal and sub.coupon_id and sub.coupon_months_left:
        sub.coupon_months_left -= 1


def _settle_invoice(
    session: Session,
    sub: Subscription,
    plan: Plan,
    interval: BillingInterval,
    payment: Payment,
    ev: NormalizedEvent,
    today: date,
) -> Invoice:
    """The invoice this payment settles: the open one named in the event or the latest open one,
    otherwise a new paid invoice."""
    invoice = session.get(Invoice, ev.invoice_id) if ev.invoice_id else None
    if invoice is None or invoice.business_id != sub.business_id:
        invoice = session.scalar(
            select(Invoice)
            .where(Invoice.subscription_id == sub.id, Invoice.status == InvoiceStatus.OPEN)
            .order_by(Invoice.issued_on.desc())
        )
    if invoice is None:
        subtotal = lifecycle.price(plan, interval)
        invoice = Invoice(
            business_id=sub.business_id,
            subscription_id=sub.id,
            currency=payment.currency,
            subtotal=subtotal,
            discount=max(Decimal(0), subtotal - payment.amount),
            total=payment.amount,
            issued_on=today,
            lines=[_line(plan, interval, subtotal)],
        )
        session.add(invoice)
    invoice.status, invoice.paid_at = InvoiceStatus.PAID, datetime.now(UTC)
    invoice.period_start = today
    invoice.period_end = sub.current_period_end
    invoice.total = payment.amount
    session.flush()
    return invoice


def _line(plan: Plan, interval: BillingInterval, amount: Decimal) -> dict[str, Any]:
    return {
        "description": f"{plan.name} plan, {interval.value}",
        "quantity": 1,
        "amount": str(amount),
    }


def _save_payment_method(
    session: Session, business_id: uuid.UUID, provider: str, card: dict[str, Any]
) -> None:
    """Keeps the provider's description of the payment method: brand, last four, expiry."""
    ref = str(card.get("ref") or "")[:120]
    if not ref:
        return
    row = session.scalar(
        select(PaymentMethod).where(
            PaymentMethod.provider == provider, PaymentMethod.provider_ref == ref
        )
    )
    for other in session.scalars(
        select(PaymentMethod).where(PaymentMethod.business_id == business_id)
    ):
        other.is_default = False
    if row is None:
        row = PaymentMethod(business_id=business_id, provider=provider, provider_ref=ref)
        session.add(row)
    last4 = str(card.get("last4") or "")
    row.brand = str(card["brand"])[:30] if card.get("brand") else None
    row.last4 = last4[-4:] if last4.isdigit() else None  # never more than the last four digits
    row.exp_month, row.exp_year, row.is_default = card.get("exp_month"), card.get("exp_year"), True


def _payment_failed(session: Session, provider: str, ev: NormalizedEvent) -> None:
    business_id = _business_id(session, ev)
    if business_id is None:
        raise UnmatchedEventError("The failed payment can't be tied to a business.")
    sub = _subscription_of(session, ev)
    if (
        ev.provider_payment_id
        and _existing_payment(session, provider, ev.provider_payment_id) is None
    ):
        session.add(
            Payment(
                business_id=business_id,
                subscription_id=sub.id if sub else None,
                provider=provider,
                provider_payment_id=ev.provider_payment_id,
                amount=ev.amount or Decimal(0),
                currency=ev.currency or "PKR",
                status=PaymentStatus.FAILED,
                method=f"{provider} online",
                reference=ev.provider_payment_id,
                paid_on=ev.occurred_at.date(),
                failure_reason=ev.failure_reason,
            )
        )
    if sub is None or sub.status is SubscriptionStatus.CANCELLED:
        return
    before = sub.status
    grace_days = int(setting(session, "billing_grace_days"))
    sub.status = SubscriptionStatus.PAST_DUE
    sub.payment_failed_at = sub.payment_failed_at or ev.occurred_at
    # The paid plan keeps working until the grace period ends; the first failure sets it.
    sub.grace_until = sub.grace_until or (ev.occurred_at.date() + timedelta(days=grace_days))
    lifecycle.record_event(
        session, sub, "payment_failed", None, from_status=before, reason=ev.failure_reason or ""
    )


def _payment_refunded(session: Session, provider: str, ev: NormalizedEvent) -> None:
    payment = _existing_payment(session, provider, ev.provider_payment_id)
    if payment is None:
        raise UnmatchedEventError("The refund is for a payment ProfitPal doesn't know.")
    refund_id = ev.refund_id or ev.event_id
    if refund_id in payment.refund_refs:
        return  # this refund was already counted
    amount = min(ev.refund_amount or Decimal(0), payment.amount - payment.refunded_amount)
    payment.refunded_amount += amount
    payment.refund_refs = [*payment.refund_refs, refund_id]
    payment.status = (
        PaymentStatus.REFUNDED
        if payment.refunded_amount >= payment.amount
        else PaymentStatus.PARTIALLY_REFUNDED
    )


def _subscription_canceled(session: Session, provider: str, ev: NormalizedEvent) -> None:
    sub = _subscription_of(session, ev)
    if sub is None:
        raise UnmatchedEventError("The cancellation is for a subscription ProfitPal doesn't know.")
    if sub.status is SubscriptionStatus.CANCELLED:
        return
    before = sub.status
    if ev.cancel_immediately:
        sub.status, sub.cancelled_at, sub.cancel_at_period_end = (
            SubscriptionStatus.CANCELLED,
            datetime.now(UTC),
            False,
        )
        action = "cancelled"
    else:
        sub.cancel_at_period_end, action = True, "cancel_scheduled"
    lifecycle.record_event(session, sub, action, None, from_status=before, provider=provider)


# --- Invoices and renewals ---


def invoice_for_manual_payment(session: Session, payment: Payment, today: date) -> Invoice:
    """A paid invoice for a payment staff recorded, so the customer can download it."""
    sub = session.get(Subscription, payment.subscription_id) if payment.subscription_id else None
    sub = sub or session.scalar(
        select(Subscription).where(Subscription.business_id == payment.business_id)
    )
    plan = session.get(Plan, sub.plan_id) if sub else None
    line = (
        {
            "description": f"{plan.name} plan, {sub.interval.value}",
            "quantity": 1,
            "amount": str(payment.amount),
        }
        if plan and sub
        else {"description": "Subscription payment", "quantity": 1, "amount": str(payment.amount)}
    )
    invoice = Invoice(
        business_id=payment.business_id,
        subscription_id=sub.id if sub else None,
        status=InvoiceStatus.PAID,
        currency=payment.currency,
        subtotal=payment.amount,
        discount=Decimal(0),
        total=payment.amount,
        issued_on=payment.paid_on or today,
        paid_at=datetime.now(UTC),
        lines=[line],
    )
    session.add(invoice)
    session.flush()
    payment.invoice_id = invoice.id
    return invoice


def create_renewal_invoices(session: Session, today: date) -> int:
    """An open invoice, RENEWAL_NOTICE_DAYS before a paid period ends, for subscriptions the
    customer renews with a payment (not cancelling). Safe to run daily."""
    created = 0
    due = session.scalars(
        select(Subscription).where(
            Subscription.status == SubscriptionStatus.ACTIVE,
            Subscription.cancel_at_period_end.is_(False),
            Subscription.current_period_end <= today + timedelta(days=RENEWAL_NOTICE_DAYS),
        )
    )
    for sub in due:
        plan = session.get(Plan, sub.plan_id)
        if plan is None or sub.current_period_end is None or plan.monthly_price == 0:
            continue
        if session.scalar(
            select(Invoice.id).where(
                Invoice.subscription_id == sub.id, Invoice.status == InvoiceStatus.OPEN
            )
        ):
            continue
        discounted = sub.coupon_id is not None and sub.coupon_months_left != 0
        coupon = session.get(Coupon, sub.coupon_id) if discounted and sub.coupon_id else None
        amounts = quote(plan, sub.interval, coupon)
        session.add(
            Invoice(
                business_id=sub.business_id,
                subscription_id=sub.id,
                status=InvoiceStatus.OPEN,
                currency=plan.currency,
                subtotal=amounts["subtotal"],
                discount=amounts["discount"],
                total=amounts["total"],
                coupon_code=coupon.code if coupon else None,
                period_start=sub.current_period_end,
                period_end=lifecycle.add_period(sub.current_period_end, sub.interval),
                issued_on=today,
                due_on=sub.current_period_end,
                lines=[_line(plan, sub.interval, amounts["subtotal"])],
            )
        )
        created += 1
    if created:
        session.commit()
    return created
