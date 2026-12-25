"""Sales orders. An order is posted as ordinary transactions, each pointing back to the order:
one sale per line (with its product, quantity and channel), a discount per discounted line,
shipping charged, shipping cost and the platform fee. The engine then reads one ledger, and every
figure traces back to the order. Editing an order replaces its transactions (the old ones are
archived, so history keeps them); refunds are added separately and survive edits."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, UnprocessableError
from app.engine.models import Role
from app.modules.audit import service as audit
from app.modules.businesses.models import Business, TaxRate
from app.modules.businesses.service import require_profile
from app.modules.catalog.models import Product, SalesChannel
from app.modules.categories.models import Category, CategoryKind
from app.modules.orders.models import OrderStatus, SalesOrder, SalesOrderLine
from app.modules.orders.schemas import OrderRequest, RefundRequest, UpdateOrderRequest
from app.modules.transactions.models import (
    PaymentStatus,
    Transaction,
    TransactionSource,
    TransactionStatus,
)
from app.modules.transactions.service import (
    AUDITED_FIELDS,
    EARLIEST_DATE,
    MAX_DAYS_AHEAD,
    business_today,
)
from app.modules.users.models import User
from app.shared.currencies import currency_decimals
from app.shared.lists import get_item
from app.shared.money import check_amount

ENTITY = "sales_order"


def _invalid(field: str, message: str) -> UnprocessableError:
    return UnprocessableError(
        message, details=[{"field": field, "message": message, "type": "invalid"}]
    )


@dataclass(slots=True)
class OrderCategories:
    sales: Category
    shipping_income: Category
    discount: Category | None
    refund: Category | None
    fee: Category | None
    shipping_cost: Category | None


def _categories(session: Session, business: Business) -> OrderCategories:
    """The categories orders post to: chosen by role (and by name for sales and shipping)."""
    active = list(
        session.scalars(
            select(Category)
            .where(Category.business_id == business.id, Category.archived_at.is_(None))
            .order_by(Category.name_key)
        )
    )
    sales = [c for c in active if c.kind is CategoryKind.INCOME and c.role is None]
    if not sales:
        raise _invalid("lines", "Add an income category for sales in Settings → Categories first.")
    by_name = {c.name_key: c for c in sales}

    def role(r: Role, prefer: CategoryKind | None = None) -> Category | None:
        found = [c for c in active if c.role is r and c.kind is not CategoryKind.INCOME]
        found.sort(key=lambda c: (c.kind is not prefer, c.name_key))
        return found[0] if found else None

    main = by_name.get("product sales", sales[0])
    return OrderCategories(
        sales=main,
        shipping_income=by_name.get("shipping charged to customers", main),
        discount=role(Role.DISCOUNT),
        refund=role(Role.REFUND),
        fee=role(Role.PAYMENT_FEE, prefer=CategoryKind.COST_OF_SALES),
        shipping_cost=role(Role.SHIPPING, prefer=CategoryKind.COST_OF_SALES),
    )


def _need(category: Category | None, what: str) -> Category:
    if category is None:
        raise _invalid("lines", f"Add a category used as “{what}” in Settings → Categories first.")
    return category


def line_total(quantity: Decimal, unit_price: Decimal, decimals: int) -> Decimal:
    """Quantity x unit price, rounded half up to the currency (quantities may have decimals)."""
    return (quantity * unit_price).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)


def _validate(
    session: Session, business: Business, body: OrderRequest, order: SalesOrder | None
) -> None:
    currency = require_profile(business).base_currency
    decimals = currency_decimals(currency)
    latest = business_today(business)
    if not EARLIEST_DATE <= body.occurred_on <= latest + timedelta(days=MAX_DAYS_AHEAD):
        raise _invalid("occurredOn", "Check the date: it is too far in the past or future.")
    if body.payment_status == "paid" and body.due_on is not None:
        raise _invalid("dueOn", "A paid order has no due date.")
    for field in ("shipping_charged", "shipping_cost", "fee"):
        check_amount(getattr(body, field), currency, field)
    taken = session.scalar(
        select(SalesOrder.id).where(
            SalesOrder.business_id == business.id,
            SalesOrder.status == OrderStatus.POSTED,
            func.lower(SalesOrder.order_number) == body.order_number.lower(),
            SalesOrder.id != (order.id if order else None),
        )
    )
    if taken is not None:
        raise ConflictError("Another order already has this number.", code="order_number_taken")
    if body.sales_channel_id is not None:
        get_item(session, SalesChannel, business.id, body.sales_channel_id, "sales channel")
    if body.tax_rate_id is not None:
        get_item(session, TaxRate, business.id, body.tax_rate_id, "tax line")
    kept = {line.product_id for line in order.lines} if order else set()
    for index, line in enumerate(body.lines):
        check_amount(line.unit_price, currency, f"lines.{index}.unitPrice")
        check_amount(line.discount, currency, f"lines.{index}.discount")
        product = get_item(session, Product, business.id, line.product_id, "product")
        if product.archived_at is not None and product.id not in kept:
            raise _invalid(
                f"lines.{index}.productId", "This product is archived. Restore it or pick another."
            )
        if line.discount and line.discount > line_total(line.quantity, line.unit_price, decimals):
            raise _invalid(
                f"lines.{index}.discount", "The discount can't be more than the line total."
            )


def _new_tx(order: SalesOrder, actor: User, currency: str, **values: Any) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        business_id=order.business_id,
        currency=currency,
        occurred_on=order.occurred_on,
        counterparty=order.customer,
        description=f"Order {order.order_number}",
        sales_channel_id=order.sales_channel_id,
        sales_order_id=order.id,
        status=TransactionStatus.POSTED,
        source=TransactionSource.ORDER,
        created_by=actor.id,
        updated_by=actor.id,
        **values,
    )


def _post(session: Session, business: Business, actor: User, order: SalesOrder) -> None:
    """Creates the order's transactions (sales, discounts, shipping, fee) with audit events."""
    currency = require_profile(business).base_currency
    decimals = currency_decimals(currency)
    cats = _categories(session, business)
    paid = order.payment_status is PaymentStatus.PAID
    income = {
        "payment_status": order.payment_status,
        "due_on": None if paid else order.due_on,
        "tax_rate_id": order.tax_rate_id,
    }
    cost = {"payment_status": PaymentStatus.PAID, "tax_rate_id": None}
    created: list[Transaction] = []
    for line in order.lines:
        total = line_total(line.quantity, line.unit_price, decimals)
        if total > 0:
            created.append(
                _new_tx(
                    order,
                    actor,
                    currency,
                    kind=CategoryKind.INCOME,
                    category_id=cats.sales.id,
                    amount=total,
                    quantity=line.quantity,
                    product_id=line.product_id,
                    **income,
                )
            )
        if line.discount:
            discount = _need(cats.discount, "Discounts")
            created.append(
                _new_tx(
                    order,
                    actor,
                    currency,
                    kind=discount.kind,
                    category_id=discount.id,
                    amount=line.discount,
                    product_id=line.product_id,
                    **income,
                )
            )
    # Order-level amounts are shared over its products by line value, so each product's margin
    # shows its own shipping and fees (and the parts add up exactly to the order's amount).
    weights = [
        line_total(line.quantity, line.unit_price, decimals) - (line.discount or 0)
        for line in order.lines
    ]
    order_level: list[tuple[Decimal | None, Category | None, dict[str, Any]]] = [
        (order.shipping_charged, cats.shipping_income, income),
        (
            order.shipping_cost,
            _need(cats.shipping_cost, "Shipping") if order.shipping_cost else None,
            cost,
        ),
        (order.fee, _need(cats.fee, "Payment & platform fees") if order.fee else None, cost),
    ]
    for amount, category, terms in order_level:
        if not amount or category is None:
            continue
        for line, part in zip(order.lines, split(amount, weights, decimals), strict=True):
            if part > 0:
                created.append(
                    _new_tx(
                        order,
                        actor,
                        currency,
                        kind=category.kind,
                        category_id=category.id,
                        amount=part,
                        product_id=line.product_id,
                        **terms,
                    )
                )
    session.add_all(created)
    session.flush()
    for tx in created:
        audit.record(
            session,
            business_id=business.id,
            entity_type="transaction",
            entity_id=tx.id,
            action="created",
            actor_id=actor.id,
            after=audit.snapshot(tx, AUDITED_FIELDS),
        )


def _archive_transactions(session: Session, order: SalesOrder, *, keep_refunds: bool) -> None:
    query = update(Transaction).where(
        Transaction.sales_order_id == order.id, Transaction.archived_at.is_(None)
    )
    if keep_refunds:
        refunds = select(Category.id).where(Category.role == Role.REFUND)
        query = query.where(Transaction.category_id.not_in(refunds))
    session.execute(query.values(archived_at=datetime.now(UTC), version=Transaction.version + 1))


def _apply(order: SalesOrder, business: Business, body: OrderRequest) -> None:
    for field in (
        "order_number",
        "occurred_on",
        "sales_channel_id",
        "customer",
        "due_on",
        "tax_rate_id",
        "shipping_charged",
        "shipping_cost",
        "fee",
    ):
        setattr(order, field, getattr(body, field))
    order.payment_status = PaymentStatus(body.payment_status.value)
    order.lines = [
        SalesOrderLine(
            business_id=business.id,
            product_id=line.product_id,
            quantity=line.quantity,
            unit_price=line.unit_price,
            discount=line.discount or None,
            position=index,
        )
        for index, line in enumerate(body.lines)
    ]


def _snapshot(order: SalesOrder) -> dict[str, Any]:
    return {
        "order_number": order.order_number,
        "occurred_on": order.occurred_on.isoformat(),
        "status": order.status.value,
        "lines": len(order.lines),
    }


def _commit(session: Session) -> None:
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if "uq_sales_orders_number" in str(exc.orig):
            raise ConflictError(
                "Another order already has this number.", code="order_number_taken"
            ) from None
        raise


def create_order(
    session: Session, business: Business, actor: User, body: OrderRequest
) -> SalesOrder:
    _validate(session, business, body, None)
    order = SalesOrder(
        id=uuid.uuid4(), business_id=business.id, status=OrderStatus.POSTED, created_by=actor.id
    )
    _apply(order, business, body)
    session.add(order)
    session.flush()
    _post(session, business, actor, order)
    audit.record(
        session,
        business_id=business.id,
        entity_type=ENTITY,
        entity_id=order.id,
        action="created",
        actor_id=actor.id,
        after=_snapshot(order),
    )
    _commit(session)
    return order


def _check_version(session: Session, order: SalesOrder, version: int) -> None:
    # Lock the row and reload it, so two edits started from the same version can't both win.
    session.refresh(order, with_for_update=True)
    if order.version != version:
        raise ConflictError(
            "This order was changed elsewhere. Reload it and try again.", code="version_conflict"
        )
    if order.status is OrderStatus.CANCELLED:
        raise ConflictError("This order is cancelled.", code="order_cancelled")


def update_order(
    session: Session, business: Business, actor: User, order: SalesOrder, body: UpdateOrderRequest
) -> None:
    _check_version(session, order, body.version)
    _validate(session, business, body, order)
    before = _snapshot(order)
    _archive_transactions(session, order, keep_refunds=True)
    _apply(order, business, body)
    order.version += 1
    session.flush()
    _post(session, business, actor, order)
    audit.record(
        session,
        business_id=business.id,
        entity_type=ENTITY,
        entity_id=order.id,
        action="updated",
        actor_id=actor.id,
        before=before,
        after=_snapshot(order),
    )
    _commit(session)


def cancel_order(
    session: Session, business: Business, actor: User, order: SalesOrder, version: int
) -> None:
    _check_version(session, order, version)
    _archive_transactions(session, order, keep_refunds=False)
    order.status = OrderStatus.CANCELLED
    order.version += 1
    audit.record(
        session,
        business_id=business.id,
        entity_type=ENTITY,
        entity_id=order.id,
        action="cancelled",
        actor_id=actor.id,
        after=_snapshot(order),
    )
    session.commit()


def refund(
    session: Session, business: Business, actor: User, order: SalesOrder, body: RefundRequest
) -> Transaction:
    if order.status is OrderStatus.CANCELLED:
        raise ConflictError("This order is cancelled.", code="order_cancelled")
    currency = require_profile(business).base_currency
    check_amount(body.amount, currency, "amount")
    if body.product_id is not None and body.product_id not in {
        line.product_id for line in order.lines
    }:
        raise _invalid("productId", "This product isn't on the order.")
    refunded = refunds_total(session, order)
    if refunded + body.amount > goods_total(order, currency_decimals(currency)) + (
        order.shipping_charged or 0
    ):
        raise _invalid("amount", "Refunds can't be more than the order total.")
    category = _need(_categories(session, business).refund, "Refunds")
    tx = _new_tx(
        order,
        actor,
        currency,
        kind=category.kind,
        category_id=category.id,
        amount=body.amount,
        quantity=body.quantity,
        product_id=body.product_id,
        payment_status=PaymentStatus.PAID,
        tax_rate_id=order.tax_rate_id,
    )
    tx.occurred_on = body.occurred_on
    session.add(tx)
    session.flush()
    audit.record(
        session,
        business_id=business.id,
        entity_type="transaction",
        entity_id=tx.id,
        action="created",
        actor_id=actor.id,
        after=audit.snapshot(tx, AUDITED_FIELDS),
    )
    audit.record(
        session,
        business_id=business.id,
        entity_type=ENTITY,
        entity_id=order.id,
        action="refunded",
        actor_id=actor.id,
        after={"amount": str(body.amount)},
    )
    session.commit()
    return tx


def split(amount: Decimal, weights: list[Decimal], decimals: int) -> list[Decimal]:
    """`amount` shared in proportion to `weights` (equally if they are all 0), rounded to the
    currency; the last share takes the rounding difference so the parts add up exactly."""
    step = Decimal(1).scaleb(-decimals)
    total = sum(weights, Decimal(0))
    if total <= 0:
        weights, total = [Decimal(1)] * len(weights), Decimal(len(weights))
    parts = [(amount * w / total).quantize(step, rounding=ROUND_HALF_UP) for w in weights[:-1]]
    return [*parts, amount - sum(parts, Decimal(0))]


def goods_total(order: SalesOrder, decimals: int) -> Decimal:
    return sum(
        (
            line_total(line.quantity, line.unit_price, decimals) - (line.discount or 0)
            for line in order.lines
        ),
        Decimal(0),
    )


def refunds_total(session: Session, order: SalesOrder) -> Decimal:
    refunds = select(Category.id).where(Category.role == Role.REFUND)
    total = session.scalar(
        select(func.sum(Transaction.amount)).where(
            Transaction.sales_order_id == order.id,
            Transaction.archived_at.is_(None),
            Transaction.category_id.in_(refunds),
        )
    )
    return total or Decimal(0)
