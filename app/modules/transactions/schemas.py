import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Any

from pydantic import Field

from app.modules.categories.models import CategoryKind
from app.modules.transactions.models import (
    Frequency,
    PaymentStatus,
    TransactionSource,
    TransactionStatus,
)
from app.shared.money import AmountInput, NonNegativeAmountInput
from app.shared.schemas import ApiSchema, RequestSchema
from app.shared.text import PrintableText

# Amounts are decimal strings in the business's base currency. Quantities allow 3 decimals.
PositiveAmount = Annotated[AmountInput, Field(gt=0)]
Quantity = Annotated[AmountInput, Field(gt=0)]
Description = Annotated[PrintableText, Field(min_length=1, max_length=500)]
Counterparty = Annotated[PrintableText, Field(min_length=1, max_length=160)]

MAX_BATCH = 50


class EntryLinks(RequestSchema):
    product_id: uuid.UUID | None = None
    service_id: uuid.UUID | None = None
    client_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None


class CreateTransactionRequest(EntryLinks):
    kind: CategoryKind
    occurred_on: date
    amount: PositiveAmount
    category_id: uuid.UUID
    description: Description | None = None
    counterparty: Counterparty | None = None
    payment_status: PaymentStatus = PaymentStatus.PAID
    amount_paid: NonNegativeAmountInput | None = None  # partial payments only
    due_on: date | None = None
    quantity: Quantity | None = None
    tax_rate_id: uuid.UUID | None = None  # tax inside the amount
    paid_on: date | None = None  # defaults: the transaction date (paid) or when marked paid
    sales_channel_id: uuid.UUID | None = None
    status: TransactionStatus = TransactionStatus.POSTED


class BatchCreateRequest(RequestSchema):
    """Saves several transactions at once (quick entry "Save all"): all or nothing."""

    source: TransactionSource = TransactionSource.MANUAL
    items: list[CreateTransactionRequest] = Field(min_length=1, max_length=MAX_BATCH)


class UpdateTransactionRequest(RequestSchema):
    """Partial update. `version` is the version the edit is based on (409 if it changed).
    `null` clears optional fields."""

    version: int = Field(ge=1)
    kind: CategoryKind | None = None
    occurred_on: date | None = None
    amount: PositiveAmount | None = None
    category_id: uuid.UUID | None = None
    description: Description | None = None
    counterparty: Counterparty | None = None
    payment_status: PaymentStatus | None = None
    amount_paid: NonNegativeAmountInput | None = None
    due_on: date | None = None
    quantity: Quantity | None = None
    tax_rate_id: uuid.UUID | None = None
    paid_on: date | None = None
    sales_channel_id: uuid.UUID | None = None
    product_id: uuid.UUID | None = None
    service_id: uuid.UUID | None = None
    client_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    status: TransactionStatus | None = None  # only draft -> posted (confirm)
    archived: bool | None = None
    duplicate_dismissed: bool | None = None


class TransactionResponse(ApiSchema):
    id: uuid.UUID
    kind: CategoryKind
    occurred_on: date
    amount: str
    currency: str
    category_id: uuid.UUID
    category_name: str
    description: str | None
    counterparty: str | None
    payment_status: PaymentStatus
    amount_paid: str | None
    outstanding: str  # what is still to be paid or received
    due_on: date | None
    is_overdue: bool  # derived from due_on and today in the business's time zone
    paid_on: date | None  # null with a payment: paid on the transaction date
    quantity: str | None
    tax_rate_id: uuid.UUID | None
    sales_channel_id: uuid.UUID | None
    sales_order_id: uuid.UUID | None  # set: it belongs to a sales order and changes with it
    product_id: uuid.UUID | None
    service_id: uuid.UUID | None
    client_id: uuid.UUID | None
    project_id: uuid.UUID | None
    status: TransactionStatus
    source: TransactionSource
    recurring_template_id: uuid.UUID | None
    possible_duplicate_of: uuid.UUID | None
    attachment_count: int
    archived_at: datetime | None
    version: int
    created_by: uuid.UUID
    updated_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


class PaymentFilter(StrEnum):
    PAID = "paid"
    UNPAID = "unpaid"
    PARTIAL = "partial"
    OVERDUE = "overdue"
    OUTSTANDING = "outstanding"  # unpaid or partial


class StatusFilter(StrEnum):
    POSTED = "posted"
    DRAFT = "draft"
    ALL = "all"


class SortOrder(StrEnum):
    NEWEST = "newest"
    OLDEST = "oldest"
    LARGEST = "largest"
    SMALLEST = "smallest"


class SummaryResponse(ApiSchema):
    """Totals of posted, unarchived transactions in [date_from, date_to]."""

    date_from: date
    date_to: date
    currency: str
    income: str
    cost_of_sales: str
    expenses: str
    gross_profit: str
    net_profit: str
    transaction_count: int
    draft_count: int  # drafts waiting for review, any date
    # Still to be received / paid, across all dates.
    receivable: str
    payable: str


class AuditEventResponse(ApiSchema):
    id: uuid.UUID
    action: str
    actor_name: str | None
    created_at: datetime
    before: dict[str, Any] | None
    after: dict[str, Any] | None


class AttachmentResponse(ApiSchema):
    id: uuid.UUID
    file_name: str
    content_type: str
    size_bytes: int
    created_at: datetime


class CreateTemplateRequest(EntryLinks):
    name: Annotated[PrintableText, Field(min_length=1, max_length=120)]
    kind: CategoryKind
    category_id: uuid.UUID
    amount: PositiveAmount
    description: Description | None = None
    counterparty: Counterparty | None = None
    payment_status: PaymentStatus = PaymentStatus.UNPAID
    frequency: Frequency
    start_on: date
    end_on: date | None = None


class UpdateTemplateRequest(RequestSchema):
    name: Annotated[PrintableText, Field(min_length=1, max_length=120)] | None = None
    category_id: uuid.UUID | None = None
    amount: PositiveAmount | None = None
    description: Description | None = None
    counterparty: Counterparty | None = None
    payment_status: PaymentStatus | None = None
    end_on: date | None = None
    active: bool | None = None
    archived: bool | None = None


class TemplateResponse(ApiSchema):
    id: uuid.UUID
    name: str
    kind: CategoryKind
    category_id: uuid.UUID
    category_name: str
    amount: str
    description: str | None
    counterparty: str | None
    payment_status: PaymentStatus
    product_id: uuid.UUID | None
    service_id: uuid.UUID | None
    client_id: uuid.UUID | None
    project_id: uuid.UUID | None
    frequency: Frequency
    start_on: date
    next_on: date
    end_on: date | None
    active: bool
    archived_at: datetime | None
    created_at: datetime
