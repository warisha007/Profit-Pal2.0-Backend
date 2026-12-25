"""Billing: what each plan includes, invoices, saved payment methods, payment providers, coupons
and the webhook inbox.

Plans, subscriptions, payments and the subscription history live with the platform tables
(app.modules.platform.models). Raw card data never reaches ProfitPal: a payment method is only the
provider's reference plus brand, last four digits and expiry, as the provider reports them.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, string_enum
from app.shared.money import money_column


class PlanFeature(Base):
    """One thing a plan includes: a feature switch (`limit` empty) or a monthly allowance."""

    __tablename__ = "plan_features"

    plan_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("plans.id", ondelete="CASCADE"), primary_key=True
    )
    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    limit: Mapped[int | None] = mapped_column(Integer)  # None: unlimited


class SubscriptionItem(UUIDPrimaryKeyMixin, Base):
    """A line of a subscription: the plan itself, or an add-on."""

    __tablename__ = "subscription_items"

    subscription_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("subscriptions.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(10))  # plan | addon
    code: Mapped[str] = mapped_column(String(40))
    description: Mapped[str] = mapped_column(String(200))
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    unit_amount: Mapped[Decimal] = mapped_column(money_column())
    currency: Mapped[str] = mapped_column(String(3))


class InvoiceStatus(StrEnum):
    OPEN = "open"  # waiting for payment
    PAID = "paid"
    VOID = "void"


class Invoice(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "invoices"
    __table_args__ = (Index("ix_invoices_business_issued", "business_id", "issued_on"),)

    number: Mapped[int] = mapped_column(Integer, Identity(start=10001), unique=True)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"))
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("subscriptions.id", ondelete="SET NULL")
    )
    status: Mapped[InvoiceStatus] = mapped_column(string_enum(InvoiceStatus))
    currency: Mapped[str] = mapped_column(String(3))
    subtotal: Mapped[Decimal] = mapped_column(money_column())
    discount: Mapped[Decimal] = mapped_column(money_column(), default=Decimal(0))
    total: Mapped[Decimal] = mapped_column(money_column())
    coupon_code: Mapped[str | None] = mapped_column(String(40))
    period_start: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date | None] = mapped_column(Date)
    issued_on: Mapped[date] = mapped_column(Date)
    due_on: Mapped[date | None] = mapped_column(Date)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lines: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)


class PaymentMethod(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A payment method as the provider describes it. Never a card number."""

    __tablename__ = "payment_methods"
    __table_args__ = (UniqueConstraint("provider", "provider_ref"),)

    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[str] = mapped_column(String(20))
    provider_ref: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(20), default="card")
    brand: Mapped[str | None] = mapped_column(String(30))
    last4: Mapped[str | None] = mapped_column(String(4))
    exp_month: Mapped[int | None] = mapped_column(Integer)
    exp_year: Mapped[int | None] = mapped_column(Integer)
    is_default: Mapped[bool] = mapped_column(Boolean, default=True)


class ComplimentaryAccess(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A person the super admin has chosen to use ProfitPal free after the trial: they get the Pro
    plan with no end date. Kept by email so it can be granted before the person signs up."""

    __tablename__ = "complimentary_access"

    email: Mapped[str] = mapped_column(String(320), unique=True)
    note: Mapped[str | None] = mapped_column(String(200))
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )


class PaymentProvider(Base):
    """Which payment providers are switched on. Their keys stay in the server's private settings."""

    __tablename__ = "payment_providers"

    code: Mapped[str] = mapped_column(String(20), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class WebhookStatus(StrEnum):
    RECEIVED = "received"
    PROCESSED = "processed"
    FAILED = "failed"
    IGNORED = "ignored"  # a kind of event ProfitPal doesn't act on


class WebhookEvent(UUIDPrimaryKeyMixin, Base):
    """Every verified webhook, once. A repeated event id is never processed twice."""

    __tablename__ = "webhook_events"
    __table_args__ = (
        UniqueConstraint("provider", "event_id", name="uq_webhook_events_provider_event"),
        Index("ix_webhook_events_status_retry", "status", "next_retry_at"),
    )

    provider: Mapped[str] = mapped_column(String(20))
    event_id: Mapped[str] = mapped_column(String(120))
    type: Mapped[str] = mapped_column(String(80))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[WebhookStatus] = mapped_column(string_enum(WebhookStatus))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CouponDuration(StrEnum):
    ONCE = "once"
    REPEATING = "repeating"
    FOREVER = "forever"


class Coupon(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "coupons"
    __table_args__ = (
        CheckConstraint(
            "(percent_off IS NOT NULL) <> (amount_off IS NOT NULL)", name="one_kind_of_discount"
        ),
    )

    code: Mapped[str] = mapped_column(String(40), unique=True)
    description: Mapped[str | None] = mapped_column(String(200))
    percent_off: Mapped[Decimal | None] = mapped_column(money_column())  # 0 < x <= 100
    amount_off: Mapped[Decimal | None] = mapped_column(money_column())
    currency: Mapped[str | None] = mapped_column(String(3))  # for amount_off
    duration: Mapped[CouponDuration] = mapped_column(string_enum(CouponDuration))
    duration_months: Mapped[int | None] = mapped_column(Integer)
    max_redemptions: Mapped[int | None] = mapped_column(Integer)
    redeemed: Mapped[int] = mapped_column(Integer, default=0)
    valid_until: Mapped[date | None] = mapped_column(Date)
    plan_codes: Mapped[list[str]] = mapped_column(JSONB, default=list)  # empty: any plan
    # The provider's own discount id, e.g. {"paddle": "dsc_..."}, for provider checkouts.
    provider_ids: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
