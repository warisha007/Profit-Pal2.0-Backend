"""Subscription rules: start (with or without a trial), change plan, extend a trial, renew,
cancel (now or at the end of the paid period), resume, and the automatic changes when a trial
or period runs out. Every change is kept in subscription_events and the staff audit log.

Online payments are on hold: renewals are recorded by staff after a payment comes in.
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.modules.businesses.models import Business
from app.modules.platform.models import (
    BillingInterval,
    Plan,
    Subscription,
    SubscriptionEvent,
    SubscriptionStatus,
)
from app.modules.platform.service import audit, setting
from app.modules.users.models import PlatformRole, User

MAX_TRIAL_EXTENSION_DAYS = 90


def add_period(start: date, interval: BillingInterval) -> date:
    """One month or one year later; the 31st becomes the month's last day when needed."""
    months = 12 if interval is BillingInterval.YEARLY else 1
    month = start.month - 1 + months
    year, month = start.year + month // 12, month % 12 + 1
    for day in (start.day, 30, 29, 28):
        try:
            return date(year, month, day)
        except ValueError:
            continue
    raise AssertionError("unreachable")  # pragma: no cover


def price(plan: Plan, interval: BillingInterval) -> Decimal:
    if interval is BillingInterval.YEARLY:
        if plan.yearly_price is None:
            raise UnprocessableError(f"{plan.name} has no yearly price.", code="no_yearly_price")
        return plan.yearly_price
    return plan.monthly_price


def monthly_value(plan: Plan, interval: BillingInterval) -> Decimal:
    """What a subscription is worth per month (yearly price / 12), for MRR and plan changes."""
    value = price(plan, interval)
    return value / 12 if interval is BillingInterval.YEARLY else value


def record_event(
    session: Session,
    sub: Subscription,
    action: str,
    actor: User | None,
    *,
    from_plan: uuid.UUID | None = None,
    from_status: SubscriptionStatus | None = None,
    **details: Any,
) -> None:
    session.add(
        SubscriptionEvent(
            subscription_id=sub.id,
            action=action,
            from_plan_id=from_plan,
            to_plan_id=sub.plan_id,
            from_status=from_status.value if from_status else None,
            to_status=sub.status.value,
            details=details,
            actor_id=actor.id if actor else None,
        )
    )
    if actor is not None and actor.platform_role is not PlatformRole.USER:
        audit(session, actor, f"subscription_{action}", "business", sub.business_id, **details)


def _plan(session: Session, plan_id: uuid.UUID, *, for_new: bool = True) -> Plan:
    plan = session.get(Plan, plan_id)
    if plan is None:
        raise NotFoundError("Plan not found.")
    if for_new and not plan.active:
        raise ConflictError("This plan is no longer offered.", code="plan_inactive")
    return plan


def get(session: Session, subscription_id: uuid.UUID) -> Subscription:
    sub = session.get(Subscription, subscription_id)
    if sub is None:
        raise NotFoundError("Subscription not found.")
    return sub


def start(
    session: Session,
    actor: User,
    business_id: uuid.UUID,
    plan_id: uuid.UUID,
    interval: BillingInterval,
    *,
    trial: bool,
    today: date,
) -> Subscription:
    if session.get(Business, business_id) is None:
        raise NotFoundError("Business not found.")
    plan = _plan(session, plan_id)
    price(plan, interval)  # the plan must offer this interval
    sub = session.scalar(select(Subscription).where(Subscription.business_id == business_id))
    before = None
    if sub is not None:
        if sub.status is not SubscriptionStatus.CANCELLED:
            raise ConflictError(
                "This business already has a subscription; change its plan instead.",
                code="subscription_exists",
            )
        before = sub.status
    else:
        sub = Subscription(business_id=business_id, plan_id=plan.id)
        session.add(sub)
    with_trial = trial and plan.trial_days > 0
    sub.plan_id, sub.interval, sub.cancel_at_period_end, sub.cancelled_at = (
        plan.id,
        interval,
        False,
        None,
    )
    if with_trial:
        sub.status = SubscriptionStatus.TRIAL
        sub.trial_ends_at = today + timedelta(days=plan.trial_days)
        sub.current_period_end = sub.trial_ends_at
    else:
        sub.status = SubscriptionStatus.ACTIVE
        sub.trial_ends_at = None
        sub.current_period_end = add_period(today, interval)
    session.flush()
    record_event(
        session,
        sub,
        "started",
        actor,
        from_status=before,
        plan=plan.code,
        interval=interval.value,
        trial=with_trial,
    )
    session.commit()
    return sub


def change_plan(
    session: Session,
    actor: User,
    sub: Subscription,
    plan_id: uuid.UUID,
    interval: BillingInterval,
    reason: str,
) -> Subscription:
    if sub.status is SubscriptionStatus.CANCELLED:
        raise ConflictError("Start a new subscription instead.", code="subscription_cancelled")
    old = _plan(session, sub.plan_id, for_new=False)
    new = _plan(session, plan_id)
    if new.id == old.id and interval is sub.interval:
        return sub
    if new.currency != old.currency:
        raise UnprocessableError("Plans in different currencies can't be swapped.")
    before, after = monthly_value(old, sub.interval), monthly_value(new, interval)
    action = "upgraded" if after > before else "downgraded" if after < before else "plan_changed"
    sub.plan_id, sub.interval = new.id, interval
    # The paid period stays as it is; the new price applies from the next renewal.
    record_event(
        session,
        sub,
        action,
        actor,
        from_plan=old.id,
        from_status=sub.status,
        plan=new.code,
        previous_plan=old.code,
        interval=interval.value,
        reason=reason,
    )
    session.commit()
    return sub


def extend_trial(
    session: Session, actor: User, sub: Subscription, days: int, reason: str, today: date
) -> Subscription:
    if not 1 <= days <= MAX_TRIAL_EXTENSION_DAYS:
        raise UnprocessableError(f"Extend by 1 to {MAX_TRIAL_EXTENSION_DAYS} days.")
    if sub.trial_ends_at is None or sub.status not in {
        SubscriptionStatus.TRIAL,
        SubscriptionStatus.PAST_DUE,
    }:
        raise ConflictError("Only a trial can be extended.", code="not_a_trial")
    before = sub.status
    sub.trial_ends_at = max(sub.trial_ends_at, today) + timedelta(days=days)
    sub.current_period_end = sub.trial_ends_at
    sub.status = SubscriptionStatus.TRIAL
    record_event(
        session,
        sub,
        "trial_extended",
        actor,
        from_status=before,
        days=days,
        trial_ends=sub.trial_ends_at.isoformat(),
        reason=reason,
    )
    session.commit()
    return sub


def renew(session: Session, actor: User, sub: Subscription, today: date) -> Subscription:
    """Records one more paid period (after the payment was received)."""
    if sub.status is SubscriptionStatus.CANCELLED:
        raise ConflictError("Start a new subscription instead.", code="subscription_cancelled")
    before = sub.status
    # A trial or lapsed subscription renews from today; an active one from its period end.
    paid_until = sub.current_period_end if sub.status is SubscriptionStatus.ACTIVE else None
    sub.current_period_end = add_period(max(paid_until or today, today), sub.interval)
    sub.status, sub.trial_ends_at, sub.cancel_at_period_end = (
        SubscriptionStatus.ACTIVE,
        None,
        False,
    )
    record_event(
        session,
        sub,
        "renewed",
        actor,
        from_status=before,
        until=sub.current_period_end.isoformat(),
    )
    session.commit()
    return sub


def cancel(
    session: Session, actor: User, sub: Subscription, reason: str, *, at_period_end: bool
) -> Subscription:
    if sub.status is SubscriptionStatus.CANCELLED:
        return sub
    before = sub.status
    if at_period_end and sub.status is SubscriptionStatus.ACTIVE and sub.current_period_end:
        sub.cancel_at_period_end = True
        action = "cancel_scheduled"
    else:
        sub.status, sub.cancelled_at, sub.cancel_at_period_end = (
            SubscriptionStatus.CANCELLED,
            datetime.now(UTC),
            False,
        )
        action = "cancelled"
    record_event(session, sub, action, actor, from_status=before, reason=reason)
    session.commit()
    return sub


def resume(session: Session, actor: User, sub: Subscription, today: date) -> Subscription:
    """Undo a scheduled cancellation, or bring a cancelled subscription back for a new period."""
    before = sub.status
    if sub.cancel_at_period_end:
        sub.cancel_at_period_end = False
    elif sub.status is SubscriptionStatus.CANCELLED:
        _plan(session, sub.plan_id)  # the plan must still be offered
        sub.status, sub.cancelled_at, sub.trial_ends_at = SubscriptionStatus.ACTIVE, None, None
        sub.current_period_end = add_period(today, sub.interval)
    else:
        raise ConflictError("Nothing to resume.", code="not_cancelled")
    record_event(session, sub, "resumed", actor, from_status=before)
    session.commit()
    return sub


def sync(session: Session, today: date) -> int:
    """Applies dates that have passed: an ended trial or unpaid period becomes past due, a
    scheduled cancellation takes effect. Returns how many subscriptions changed."""
    changed = 0
    due = session.scalars(
        select(Subscription).where(
            Subscription.status.in_([SubscriptionStatus.TRIAL, SubscriptionStatus.ACTIVE]),
            Subscription.current_period_end < today,
        )
    )
    for sub in due:
        before = sub.status
        if sub.cancel_at_period_end:
            sub.status, sub.cancelled_at, sub.cancel_at_period_end = (
                SubscriptionStatus.CANCELLED,
                datetime.now(UTC),
                False,
            )
            action = "cancelled"
        else:
            sub.status = SubscriptionStatus.PAST_DUE
            action = "trial_ended" if before is SubscriptionStatus.TRIAL else "period_ended"
            if before is SubscriptionStatus.ACTIVE and sub.grace_until is None:
                # The paid plan keeps working for the grace period (no grace for an ended trial).
                grace_days = int(setting(session, "billing_grace_days"))
                sub.grace_until = (sub.current_period_end or today) + timedelta(days=grace_days)
        record_event(session, sub, action, None, from_status=before)
        changed += 1
    if changed:
        session.commit()
    return changed
