"""Transaction rules: validation, duplicate flags, audit trail, filters and totals.

Every function takes the caller's business (derived from the token) and only ever touches rows
of that business. Changes and their audit events are committed together by the caller.
"""

import uuid
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Select, UnaryExpression, func, or_, select
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, UnprocessableError
from app.modules.audit import service as audit
from app.modules.businesses.models import Business, TaxRate
from app.modules.businesses.service import require_profile
from app.modules.catalog.models import Client, Product, Project, SalesChannel, Service
from app.modules.categories.models import Category, CategoryKind
from app.modules.transactions.models import (
    Attachment,
    PaymentStatus,
    Transaction,
    TransactionSource,
    TransactionStatus,
)
from app.modules.transactions.schemas import (
    CreateTransactionRequest,
    PaymentFilter,
    SortOrder,
    StatusFilter,
    UpdateTransactionRequest,
)
from app.modules.users.models import User
from app.shared.lists import get_item
from app.shared.money import check_amount
from app.shared.periods import local_today

ENTITY = "transaction"
AUDITED_FIELDS = (
    "kind",
    "occurred_on",
    "amount",
    "currency",
    "category_id",
    "description",
    "counterparty",
    "payment_status",
    "amount_paid",
    "due_on",
    "quantity",
    "tax_rate_id",
    "paid_on",
    "sales_channel_id",
    "product_id",
    "service_id",
    "client_id",
    "project_id",
    "status",
    "archived_at",
    "duplicate_dismissed",
)
LINKS: dict[str, tuple[type[Product | Service | Client | Project], str]] = {
    "product_id": (Product, "product"),
    "service_id": (Service, "service"),
    "client_id": (Client, "client"),
    "project_id": (Project, "project"),
}
# Dates outside this window are almost always typos (e.g. 2062 instead of 2026).
EARLIEST_DATE = date(1990, 1, 1)
MAX_DAYS_AHEAD = 366
DUPLICATE_WINDOW_DAYS = 3
# What can change on a transaction created by a sales order (payment follow-up only).
ORDER_EDITABLE = {
    "version",
    "payment_status",
    "amount_paid",
    "paid_on",
    "due_on",
    "duplicate_dismissed",
}


def business_today(business: Business) -> date:
    return local_today(ZoneInfo(require_profile(business).timezone))


def _invalid(field: str, message: str, kind: str = "invalid") -> UnprocessableError:
    return UnprocessableError(message, details=[{"field": field, "message": message, "type": kind}])


@dataclass(slots=True)
class Entry:
    """The fields shared by transactions and recurring templates, after a create or update."""

    kind: CategoryKind
    category_id: uuid.UUID
    amount: Decimal
    payment_status: PaymentStatus
    amount_paid: Decimal | None
    links: dict[str, uuid.UUID | None]


def validate_entry(
    session: Session, business: Business, entry: Entry, *, category_changed: bool
) -> Category:
    """Category must exist, match the kind and (when newly chosen) be active; amounts must fit the
    currency; partial payments need a paid amount below the total; links must be this business's."""
    currency = require_profile(business).base_currency
    category = get_item(session, Category, business.id, entry.category_id, "category")
    if category.kind != entry.kind:
        raise _invalid("categoryId", "This category is for a different kind of transaction.")
    if category_changed and category.archived_at is not None:
        raise _invalid("categoryId", "This category is archived. Restore it or pick another.")
    check_amount(entry.amount, currency, "amount")

    if entry.payment_status is PaymentStatus.PARTIAL:
        if entry.amount_paid is None:
            raise _invalid("amountPaid", "Enter how much has been paid so far.", "missing")
        check_amount(entry.amount_paid, currency, "amountPaid")
        if not Decimal(0) < entry.amount_paid < entry.amount:
            raise _invalid(
                "amountPaid", "A partial payment must be more than 0 and less than the amount."
            )
    elif entry.amount_paid is not None:
        raise _invalid("amountPaid", "Only partial payments have a paid amount.")

    for field, value in entry.links.items():
        if value is not None:
            model, label = LINKS[field]
            get_item(session, model, business.id, value, label)
    return category


def _check_dates(business: Business, occurred_on: date, due_on: date | None) -> None:
    latest = business_today(business) + timedelta(days=MAX_DAYS_AHEAD)
    if not EARLIEST_DATE <= occurred_on <= latest:
        raise _invalid("occurredOn", "Check the date: it is too far in the past or future.")
    if due_on is not None and not EARLIEST_DATE <= due_on <= latest + timedelta(
        days=MAX_DAYS_AHEAD
    ):
        raise _invalid("dueOn", "Check the due date: it is too far in the past or future.")


def _find_duplicate(session: Session, transaction: Transaction) -> uuid.UUID | None:
    """An earlier transaction with the same kind and amount within a few days, whose counterparty
    (or, without one, description) matches. Flagged for review, never blocked."""
    window = timedelta(days=DUPLICATE_WINDOW_DAYS)
    query = select(Transaction.id).where(
        Transaction.business_id == transaction.business_id,
        Transaction.kind == transaction.kind,
        Transaction.amount == transaction.amount,
        Transaction.occurred_on.between(
            transaction.occurred_on - window, transaction.occurred_on + window
        ),
        Transaction.archived_at.is_(None),
        Transaction.id != transaction.id,
    )
    if transaction.counterparty:
        query = query.where(
            func.lower(Transaction.counterparty) == transaction.counterparty.lower()
        )
    elif transaction.description:
        query = query.where(func.lower(Transaction.description) == transaction.description.lower())
    return session.scalar(query.order_by(Transaction.created_at).limit(1))


def create_transaction(
    session: Session,
    business: Business,
    actor: User,
    body: CreateTransactionRequest,
    *,
    source: TransactionSource = TransactionSource.MANUAL,
) -> Transaction:
    links = {field: getattr(body, field) for field in LINKS}
    entry = Entry(
        body.kind, body.category_id, body.amount, body.payment_status, body.amount_paid, links
    )
    validate_entry(session, business, entry, category_changed=True)
    _check_dates(business, body.occurred_on, body.due_on)
    _check_payment(session, business, body.payment_status, body.paid_on, body.tax_rate_id)
    _check_channel(session, business, body.sales_channel_id)

    transaction = Transaction(
        id=uuid.uuid4(),
        business_id=business.id,
        kind=body.kind,
        occurred_on=body.occurred_on,
        amount=body.amount,
        currency=require_profile(business).base_currency,
        category_id=body.category_id,
        description=body.description,
        counterparty=body.counterparty,
        payment_status=body.payment_status,
        amount_paid=body.amount_paid,
        due_on=body.due_on,
        quantity=body.quantity,
        tax_rate_id=body.tax_rate_id,
        paid_on=body.paid_on,
        sales_channel_id=body.sales_channel_id,
        status=body.status,
        source=source,
        created_by=actor.id,
        updated_by=actor.id,
        **links,
    )
    transaction.duplicate_of_id = _find_duplicate(session, transaction)
    session.add(transaction)
    session.flush()
    audit.record(
        session,
        business_id=business.id,
        entity_type=ENTITY,
        entity_id=transaction.id,
        action="created",
        actor_id=actor.id,
        after=audit.snapshot(transaction, AUDITED_FIELDS),
    )
    return transaction


def update_transaction(
    session: Session,
    business: Business,
    actor: User,
    transaction: Transaction,
    body: UpdateTransactionRequest,
) -> None:
    # Lock the row and reload it, so two edits started from the same version can't both win.
    session.refresh(transaction, with_for_update=True)
    if body.version != transaction.version:
        raise ConflictError(
            "This transaction was changed elsewhere. Reload it and try again.",
            code="version_conflict",
        )
    sent = body.model_fields_set
    if transaction.sales_order_id is not None and sent - ORDER_EDITABLE:
        raise ConflictError(
            "This transaction belongs to a sales order. Change the order instead.",
            code="order_owned",
        )
    before = audit.snapshot(transaction, AUDITED_FIELDS)

    for field in ("kind", "occurred_on", "amount", "category_id", "payment_status"):
        if (value := getattr(body, field)) is not None:
            setattr(transaction, field, value)
    fields = ("description", "counterparty", "amount_paid", "due_on", "quantity", "tax_rate_id")
    if "sales_channel_id" in sent:
        _check_channel(session, business, body.sales_channel_id)
    for field in (*fields, "paid_on", "sales_channel_id", *LINKS):
        if field in sent:
            setattr(transaction, field, getattr(body, field))
    if body.payment_status is not None and body.payment_status is not PaymentStatus.PARTIAL:
        transaction.amount_paid = None
    _track_payment_date(business, transaction, before, sent)
    if body.status is not None and body.status is not transaction.status:
        if body.status is TransactionStatus.DRAFT:
            raise _invalid("status", "A posted transaction can't go back to draft.")
        transaction.status = body.status
    if body.duplicate_dismissed is not None:
        transaction.duplicate_dismissed = body.duplicate_dismissed
    if body.archived is not None:
        set_archived(transaction, body.archived)

    links = {field: getattr(transaction, field) for field in LINKS}
    entry = Entry(
        transaction.kind,
        transaction.category_id,
        transaction.amount,
        transaction.payment_status,
        transaction.amount_paid,
        links,
    )
    validate_entry(
        session,
        business,
        entry,
        category_changed=before["category_id"] != str(transaction.category_id),
    )
    _check_dates(business, transaction.occurred_on, transaction.due_on)
    _check_payment(
        session, business, transaction.payment_status, transaction.paid_on, transaction.tax_rate_id
    )

    old, new = audit.changes(before, audit.snapshot(transaction, AUDITED_FIELDS))
    if not new:
        return
    transaction.version += 1
    transaction.updated_by = actor.id
    audit.record(
        session,
        business_id=business.id,
        entity_type=ENTITY,
        entity_id=transaction.id,
        action=_action(old, new),
        actor_id=actor.id,
        before=old,
        after=new,
    )


def _check_channel(session: Session, business: Business, channel_id: uuid.UUID | None) -> None:
    if channel_id is not None:
        get_item(session, SalesChannel, business.id, channel_id, "sales channel")


def _check_payment(
    session: Session,
    business: Business,
    payment_status: PaymentStatus,
    paid_on: date | None,
    tax_rate_id: uuid.UUID | None,
) -> None:
    if paid_on is not None:
        if payment_status is PaymentStatus.UNPAID:
            raise _invalid("paidOn", "An unpaid transaction has no payment date.")
        _check_dates(business, paid_on, None)
    if tax_rate_id is not None:
        get_item(session, TaxRate, business.id, tax_rate_id, "tax line")


def _track_payment_date(
    business: Business, transaction: Transaction, before: dict[str, Any], sent: set[str]
) -> None:
    """Cash moves when money changes hands: marking a transaction paid (or paying more of it)
    dates the payment today, unless a payment date was sent."""
    if transaction.payment_status is PaymentStatus.UNPAID:
        transaction.paid_on = None
        return
    if "paid_on" in sent:
        return
    status_changed = before["payment_status"] != transaction.payment_status.value
    paid_more = (
        before["amount_paid"] != audit.snapshot(transaction, ("amount_paid",))["amount_paid"]
    )
    if status_changed or (transaction.payment_status is PaymentStatus.PARTIAL and paid_more):
        transaction.paid_on = business_today(business)


def set_archived(transaction: Transaction, archived: bool) -> None:
    if archived and transaction.archived_at is None:
        transaction.archived_at = datetime.now(UTC)
    elif not archived:
        transaction.archived_at = None


def _action(old: dict[str, Any], new: dict[str, Any]) -> str:
    if "archived_at" in new:
        return "archived" if new["archived_at"] else "restored"
    if new.get("status") == TransactionStatus.POSTED.value and old.get("status") == "draft":
        return "confirmed"
    return "updated"


@dataclass(slots=True)
class Filters:
    date_from: date | None = None
    date_to: date | None = None
    kinds: list[CategoryKind] = dataclass_field(default_factory=list)
    category_ids: list[uuid.UUID] = dataclass_field(default_factory=list)
    paid_from: date | None = None  # payment date (cash moved), paid or part-paid only
    paid_to: date | None = None
    owed_on: date | None = None  # still owed (unpaid or part-paid), dated on or before
    payment: PaymentFilter | None = None
    status: StatusFilter = StatusFilter.ALL
    search: str | None = None  # counterparty or description
    product_id: uuid.UUID | None = None
    service_id: uuid.UUID | None = None
    client_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    channel_id: uuid.UUID | None = None
    order_id: uuid.UUID | None = None
    include_archived: bool = False


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def filtered_query(business: Business, filters: Filters, today: date) -> Select[tuple[Transaction]]:
    query = select(Transaction).where(Transaction.business_id == business.id)
    if not filters.include_archived:
        query = query.where(Transaction.archived_at.is_(None))
    if filters.date_from:
        query = query.where(Transaction.occurred_on >= filters.date_from)
    if filters.date_to:
        query = query.where(Transaction.occurred_on <= filters.date_to)
    if filters.kinds:
        query = query.where(Transaction.kind.in_(filters.kinds))
    if filters.status is not StatusFilter.ALL:
        query = query.where(Transaction.status == TransactionStatus(filters.status.value))
    if filters.category_ids:
        query = query.where(Transaction.category_id.in_(filters.category_ids))
    if filters.paid_from or filters.paid_to:
        paid_date = func.coalesce(Transaction.paid_on, Transaction.occurred_on)
        query = query.where(Transaction.payment_status != PaymentStatus.UNPAID)
        if filters.paid_from:
            query = query.where(paid_date >= filters.paid_from)
        if filters.paid_to:
            query = query.where(paid_date <= filters.paid_to)
    if filters.owed_on:
        query = query.where(
            Transaction.payment_status != PaymentStatus.PAID,
            Transaction.occurred_on <= filters.owed_on,
        )
    for field in ("product_id", "service_id", "project_id"):
        if (value := getattr(filters, field)) is not None:
            query = query.where(getattr(Transaction, field) == value)
    if filters.client_id is not None:
        # A project's client also owns the project's transactions (as in the profit figures).
        projects = select(Project.id).where(Project.client_id == filters.client_id)
        query = query.where(
            or_(Transaction.client_id == filters.client_id, Transaction.project_id.in_(projects))
        )
    if filters.channel_id is not None:
        query = query.where(Transaction.sales_channel_id == filters.channel_id)
    if filters.order_id is not None:
        query = query.where(Transaction.sales_order_id == filters.order_id)
    if filters.search:
        pattern = f"%{_escape_like(filters.search.strip())}%"
        query = query.where(
            or_(
                Transaction.counterparty.ilike(pattern, escape="\\"),
                Transaction.description.ilike(pattern, escape="\\"),
            )
        )
    not_paid = Transaction.payment_status != PaymentStatus.PAID
    match filters.payment:
        case PaymentFilter.OVERDUE:
            query = query.where(not_paid, Transaction.due_on < today)
        case PaymentFilter.OUTSTANDING:
            query = query.where(not_paid)
        case PaymentFilter.PAID | PaymentFilter.UNPAID | PaymentFilter.PARTIAL as payment:
            query = query.where(Transaction.payment_status == PaymentStatus(payment.value))
    return query


SORTS: dict[SortOrder, tuple[UnaryExpression[Any], ...]] = {
    SortOrder.NEWEST: (Transaction.occurred_on.desc(), Transaction.created_at.desc()),
    SortOrder.OLDEST: (Transaction.occurred_on.asc(), Transaction.created_at.asc()),
    SortOrder.LARGEST: (Transaction.amount.desc(), Transaction.occurred_on.desc()),
    SortOrder.SMALLEST: (Transaction.amount.asc(), Transaction.occurred_on.desc()),
}


def list_transactions(
    session: Session,
    business: Business,
    filters: Filters,
    *,
    sort: SortOrder,
    limit: int,
    offset: int,
) -> tuple[list[Transaction], int]:
    query = filtered_query(business, filters, business_today(business))
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    items = session.scalars(
        query.order_by(*SORTS[sort], Transaction.id).limit(limit).offset(offset)
    ).all()
    return list(items), total


def outstanding(transaction: Transaction) -> Decimal:
    if transaction.payment_status is PaymentStatus.PAID:
        return Decimal(0)
    return transaction.amount - (transaction.amount_paid or Decimal(0))


def is_overdue(transaction: Transaction, today: date) -> bool:
    return (
        transaction.payment_status is not PaymentStatus.PAID
        and transaction.due_on is not None
        and transaction.due_on < today
    )


def attachment_counts(session: Session, transaction_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not transaction_ids:
        return {}
    rows = session.execute(
        select(Attachment.transaction_id, func.count())
        .where(Attachment.transaction_id.in_(transaction_ids), Attachment.archived_at.is_(None))
        .group_by(Attachment.transaction_id)
    )
    return dict(rows.tuples().all())


def category_names(
    session: Session, business: Business, ids: set[uuid.UUID]
) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = session.execute(
        select(Category.id, Category.name).where(
            Category.business_id == business.id, Category.id.in_(ids)
        )
    )
    return dict(rows.tuples().all())


@dataclass(slots=True)
class Summary:
    income: Decimal
    cost_of_sales: Decimal
    expenses: Decimal
    count: int
    drafts: int
    receivable: Decimal
    payable: Decimal

    @property
    def gross_profit(self) -> Decimal:
        return self.income - self.cost_of_sales

    @property
    def net_profit(self) -> Decimal:
        return self.gross_profit - self.expenses


def summarize(session: Session, business: Business, date_from: date, date_to: date) -> Summary:
    """Exact totals in the database. Drafts and archived transactions never count."""
    counted = (
        Transaction.business_id == business.id,
        Transaction.archived_at.is_(None),
        Transaction.status == TransactionStatus.POSTED,
    )
    totals: dict[CategoryKind, Decimal] = {kind: Decimal(0) for kind in CategoryKind}
    count = 0
    for kind, total, rows in session.execute(
        select(Transaction.kind, func.sum(Transaction.amount), func.count())
        .where(*counted, Transaction.occurred_on.between(date_from, date_to))
        .group_by(Transaction.kind)
    ):
        totals[kind] = total
        count += rows

    unpaid = func.sum(Transaction.amount - func.coalesce(Transaction.amount_paid, 0))
    owed: dict[CategoryKind, Decimal] = {kind: Decimal(0) for kind in CategoryKind}
    for kind, total in session.execute(
        select(Transaction.kind, unpaid)
        .where(*counted, Transaction.payment_status != PaymentStatus.PAID)
        .group_by(Transaction.kind)
    ):
        owed[kind] = total

    drafts = session.scalar(
        select(func.count()).where(
            Transaction.business_id == business.id,
            Transaction.archived_at.is_(None),
            Transaction.status == TransactionStatus.DRAFT,
        )
    )
    return Summary(
        income=totals[CategoryKind.INCOME],
        cost_of_sales=totals[CategoryKind.COST_OF_SALES],
        expenses=totals[CategoryKind.EXPENSE],
        count=count,
        drafts=drafts or 0,
        receivable=owed[CategoryKind.INCOME],
        payable=owed[CategoryKind.COST_OF_SALES] + owed[CategoryKind.EXPENSE],
    )


def has_transactions(session: Session, business: Business) -> bool:
    return (
        session.scalar(
            select(Transaction.id).where(Transaction.business_id == business.id).limit(1)
        )
        is not None
    )
