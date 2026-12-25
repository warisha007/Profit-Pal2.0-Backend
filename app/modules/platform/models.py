"""Platform operations: admin actions (audit), support sessions, account status history, plans,
subscriptions, payments and platform settings. None of these hold a business's financial data."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, string_enum
from app.shared.money import money_column


class AdminAction(UUIDPrimaryKeyMixin, Base):
    """Every action by platform staff, including each page viewed in a support session."""

    __tablename__ = "admin_actions"
    __table_args__ = (Index("ix_admin_actions_created", "created_at"),)

    actor_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    action: Mapped[str] = mapped_column(String(60))
    target_type: Mapped[str] = mapped_column(String(40))
    target_id: Mapped[str | None] = mapped_column(String(80))
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class SupportSession(UUIDPrimaryKeyMixin, Base):
    """Temporary, read-only access by one staff member to one business, for a stated reason."""

    __tablename__ = "support_sessions"
    __table_args__ = (Index("ix_support_sessions_admin", "admin_id", "ended_at"),)

    admin_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"))
    reason: Mapped[str] = mapped_column(String(500))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AccountStatusChange(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "account_status_history"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # Plain strings (values from AccountStatus): two enum columns would clash on the check name.
    from_status: Mapped[str] = mapped_column(String(32))
    to_status: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(String(500))
    actor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class Plan(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "plans"

    code: Mapped[str] = mapped_column(String(40), unique=True)
    name: Mapped[str] = mapped_column(String(80))
    monthly_price: Mapped[Decimal] = mapped_column(money_column())
    yearly_price: Mapped[Decimal | None] = mapped_column(money_column())  # None: monthly only
    trial_days: Mapped[int] = mapped_column(Integer, default=14, server_default="14")
    # The provider's own price ids, e.g. {"paddle": {"monthly": "pri_...", "yearly": "pri_..."}}.
    provider_prices: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default="{}"
    )
    currency: Mapped[str] = mapped_column(String(3))
    features: Mapped[list[str]] = mapped_column(JSONB, default=list)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class SubscriptionStatus(StrEnum):
    TRIAL = "trial"
    ACTIVE = "active"
    PAST_DUE = "past_due"
    CANCELLED = "cancelled"


class BillingInterval(StrEnum):
    MONTHLY = "monthly"
    YEARLY = "yearly"


class Subscription(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "subscriptions"

    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="CASCADE"), unique=True
    )
    plan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("plans.id", ondelete="RESTRICT"))
    status: Mapped[SubscriptionStatus] = mapped_column(string_enum(SubscriptionStatus))
    current_period_end: Mapped[date | None]
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # for churn
    interval: Mapped[BillingInterval] = mapped_column(
        string_enum(BillingInterval), server_default=BillingInterval.MONTHLY.value
    )
    trial_ends_at: Mapped[date | None]
    # Cancelled by request but paid up: stays active until current_period_end, then cancels.
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, server_default="false")
    # Who collects the money: "manual" (staff record payments) or a payment provider.
    provider: Mapped[str] = mapped_column(String(20), server_default="manual")
    provider_subscription_id: Mapped[str | None] = mapped_column(String(120), index=True)
    # After a failed or missed payment the plan keeps working until this date.
    grace_until: Mapped[date | None]
    payment_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    coupon_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("coupons.id", ondelete="SET NULL")
    )
    coupon_months_left: Mapped[int | None] = mapped_column(Integer)  # None with a coupon: forever


class SubscriptionEvent(UUIDPrimaryKeyMixin, Base):
    """Subscription history: every start, plan change, trial extension, renewal and cancellation.
    `actor_id` is None for automatic changes (a trial or period running out)."""

    __tablename__ = "subscription_events"

    subscription_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("subscriptions.id", ondelete="CASCADE"), index=True
    )
    action: Mapped[str] = mapped_column(String(40))
    from_plan_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("plans.id", ondelete="SET NULL")
    )
    to_plan_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("plans.id", ondelete="SET NULL")
    )
    from_status: Mapped[str | None] = mapped_column(String(32))
    to_status: Mapped[str | None] = mapped_column(String(32))
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PaymentStatus(StrEnum):
    PENDING = "pending"
    PAID = "paid"
    FAILED = "failed"
    PARTIALLY_REFUNDED = "partially_refunded"
    REFUNDED = "refunded"


class Payment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A subscription payment: recorded by staff, or reported by a payment provider."""

    __tablename__ = "payments"
    __table_args__ = (UniqueConstraint("provider", "provider_payment_id"),)

    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="CASCADE"), index=True
    )
    amount: Mapped[Decimal] = mapped_column(money_column())
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[PaymentStatus] = mapped_column(string_enum(PaymentStatus))
    method: Mapped[str] = mapped_column(String(40))
    reference: Mapped[str | None] = mapped_column(String(120))
    paid_on: Mapped[date]
    refunded_amount: Mapped[Decimal] = mapped_column(money_column(), default=Decimal(0))
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("subscriptions.id", ondelete="SET NULL")
    )
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("invoices.id", ondelete="SET NULL")
    )
    provider: Mapped[str] = mapped_column(String(20), server_default="manual")
    # The provider's id for this payment: the same payment can never be recorded twice.
    provider_payment_id: Mapped[str | None] = mapped_column(String(120))
    refund_refs: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    failure_reason: Mapped[str | None] = mapped_column(String(200))
    refund_reason: Mapped[str | None] = mapped_column(Text)
    # Who recorded it; empty for payments a payment provider reported.
    recorded_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )


class PlatformSetting(Base):
    __tablename__ = "platform_settings"

    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB)
    updated_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), onupdate=text("now()")
    )
