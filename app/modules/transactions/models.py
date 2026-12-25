"""Income and expense records, the templates that repeat them, and their attachments."""

import uuid
from datetime import date
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Numeric, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import (
    ArchivableMixin,
    Base,
    BusinessRow,
    TimestampMixin,
    string_enum,
)
from app.modules.categories.models import CategoryKind
from app.shared.money import money_column


class PaymentStatus(StrEnum):
    PAID = "paid"
    UNPAID = "unpaid"
    PARTIAL = "partial"


class TransactionStatus(StrEnum):
    DRAFT = "draft"  # waiting for review (recurring); excluded from every total
    POSTED = "posted"


class TransactionSource(StrEnum):
    MANUAL = "manual"
    RECURRING = "recurring"
    QUICK_ENTRY = "quick_entry"
    IMPORT = "import"
    ORDER = "order"  # created by a sales order


class Frequency(StrEnum):
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    YEARLY = "yearly"


class ActorsMixin:
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    updated_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))


class EntryFieldsMixin:
    """What a transaction and a recurring template both describe."""

    kind: Mapped[CategoryKind] = mapped_column(string_enum(CategoryKind))
    category_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("categories.id", ondelete="RESTRICT"))
    amount: Mapped[Decimal] = mapped_column(money_column())
    currency: Mapped[str] = mapped_column(String(3))  # the business's base currency
    description: Mapped[str | None] = mapped_column(String(500))
    counterparty: Mapped[str | None] = mapped_column(String(160))
    product_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("products.id", ondelete="RESTRICT")
    )
    service_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("services.id", ondelete="RESTRICT")
    )
    client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("clients.id", ondelete="RESTRICT")
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT")
    )


class RecurringTemplate(
    BusinessRow,
    EntryFieldsMixin,
    ActorsMixin,
    ArchivableMixin,
    TimestampMixin,
    Base,
):
    __tablename__ = "recurring_templates"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint("end_on IS NULL OR end_on >= start_on", name="end_after_start"),
        Index("ix_recurring_templates_due", "business_id", "next_on"),
    )

    name: Mapped[str] = mapped_column(String(120))
    payment_status: Mapped[PaymentStatus] = mapped_column(string_enum(PaymentStatus))
    frequency: Mapped[Frequency] = mapped_column(string_enum(Frequency))
    start_on: Mapped[date]  # also the anchor day for monthly/quarterly/yearly repeats
    next_on: Mapped[date]  # next date a draft is due
    end_on: Mapped[date | None]
    active: Mapped[bool] = mapped_column(default=True, server_default=text("true"))


class Transaction(
    BusinessRow,
    EntryFieldsMixin,
    ActorsMixin,
    ArchivableMixin,
    TimestampMixin,
    Base,
):
    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint("quantity IS NULL OR quantity > 0", name="quantity_positive"),
        CheckConstraint(
            "(payment_status = 'partial') = (amount_paid IS NOT NULL)", name="partial_has_paid"
        ),
        CheckConstraint(
            "amount_paid IS NULL OR (amount_paid > 0 AND amount_paid < amount)",
            name="paid_within_amount",
        ),
        Index("ix_transactions_business_date", "business_id", "occurred_on"),
        # A recurring template creates at most one transaction per date.
        Index(
            "uq_transactions_recurring_date",
            "recurring_template_id",
            "occurred_on",
            unique=True,
            postgresql_where=text("recurring_template_id IS NOT NULL"),
        ),
    )

    occurred_on: Mapped[date]  # the business's local calendar date
    payment_status: Mapped[PaymentStatus] = mapped_column(string_enum(PaymentStatus))
    amount_paid: Mapped[Decimal | None] = mapped_column(money_column())  # partial payments only
    due_on: Mapped[date | None]  # overdue is derived from this, never stored
    # When it was marked paid (or last part-paid); None: paid on `occurred_on` (or not paid).
    paid_on: Mapped[date | None]
    # A tax line whose tax is inside `amount` (amount * rate / (100 + rate)).
    tax_rate_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tax_rates.id", ondelete="RESTRICT")
    )
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(14, 3))
    status: Mapped[TransactionStatus] = mapped_column(string_enum(TransactionStatus))
    source: Mapped[TransactionSource] = mapped_column(string_enum(TransactionSource))
    recurring_template_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("recurring_templates.id", ondelete="RESTRICT")
    )
    # The import that created it, so the whole batch can be reverted at once.
    sales_channel_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_channels.id", ondelete="RESTRICT")
    )
    # Set on transactions created by a sales order; they change only through the order.
    sales_order_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_orders.id", ondelete="RESTRICT"), index=True
    )
    import_batch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("import_batches.id", ondelete="RESTRICT")
    )
    # Flagged (never blocked) when it looks like an existing transaction.
    duplicate_of_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("transactions.id", ondelete="RESTRICT")
    )
    duplicate_dismissed: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    # Optimistic locking: an edit must name the version it was based on.
    version: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))


class Attachment(BusinessRow, ArchivableMixin, TimestampMixin, Base):
    __tablename__ = "attachments"
    __table_args__ = (
        CheckConstraint("size_bytes > 0", name="size_positive"),
        Index("ix_attachments_transaction", "transaction_id"),
    )

    transaction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("transactions.id", ondelete="RESTRICT")
    )
    file_name: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int]
    storage_path: Mapped[str] = mapped_column(String(300))
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
