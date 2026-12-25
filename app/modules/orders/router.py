"""Sales orders (product mode): each order posts its own transactions (see service.py)."""

import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.api.dependencies import (
    CurrentBusiness,
    CurrentUser,
    DbSession,
    ManagedBusiness,
    require_feature,
)
from app.modules.businesses.models import Business
from app.modules.businesses.service import require_profile
from app.modules.catalog.models import Product
from app.modules.orders import service
from app.modules.orders.models import OrderStatus, SalesOrder
from app.modules.orders.schemas import (
    CancelRequest,
    OrderLineResponse,
    OrderPayment,
    OrderRequest,
    OrderResponse,
    RefundRequest,
    UpdateOrderRequest,
)
from app.shared.currencies import currency_decimals
from app.shared.lists import get_item
from app.shared.money import format_amount
from app.shared.schemas import Page, PageParams

router = APIRouter(
    prefix="/sales-orders", tags=["sales orders"], dependencies=[require_feature("sales_orders")]
)


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _responses(
    session: Session, business: Business, orders: list[SalesOrder]
) -> list[OrderResponse]:
    currency = require_profile(business).base_currency
    decimals = currency_decimals(currency)
    product_ids = {line.product_id for order in orders for line in order.lines}
    names = dict(
        session.execute(select(Product.id, Product.name).where(Product.id.in_(product_ids)))
        .tuples()
        .all()
    )

    def money(value: Decimal | None) -> str | None:
        return format_amount(value, currency)

    return [
        OrderResponse(
            id=order.id,
            order_number=order.order_number,
            occurred_on=order.occurred_on,
            sales_channel_id=order.sales_channel_id,
            customer=order.customer,
            payment_status=OrderPayment(order.payment_status.value),
            due_on=order.due_on,
            tax_rate_id=order.tax_rate_id,
            shipping_charged=money(order.shipping_charged),
            shipping_cost=money(order.shipping_cost),
            fee=money(order.fee),
            status=order.status,
            lines=[
                OrderLineResponse(
                    product_id=line.product_id,
                    product_name=names.get(line.product_id, ""),
                    quantity=f"{line.quantity.normalize():f}",
                    unit_price=format_amount(line.unit_price, currency),
                    discount=money(line.discount),
                    total=format_amount(
                        service.line_total(line.quantity, line.unit_price, decimals)
                        - (line.discount or 0),
                        currency,
                    ),
                )
                for line in order.lines
            ],
            goods_total=format_amount(service.goods_total(order, decimals), currency),
            refunds_total=format_amount(service.refunds_total(session, order), currency),
            version=order.version,
            created_at=order.created_at,
            updated_at=order.updated_at,
        )
        for order in orders
    ]


def _one(session: Session, business: Business, order: SalesOrder) -> OrderResponse:
    session.refresh(order)
    return _responses(session, business, [order])[0]


@router.get("", response_model=Page[OrderResponse], summary="List sales orders")
def list_orders(
    business: CurrentBusiness,
    session: DbSession,
    page: Annotated[PageParams, Depends()],
    date_from: Annotated[date | None, Query(alias="dateFrom")] = None,
    date_to: Annotated[date | None, Query(alias="dateTo")] = None,
    channel_id: Annotated[uuid.UUID | None, Query(alias="channelId")] = None,
    product_id: Annotated[uuid.UUID | None, Query(alias="productId")] = None,
    status_filter: Annotated[OrderStatus | None, Query(alias="status")] = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
) -> Page[OrderResponse]:
    conditions = [SalesOrder.business_id == business.id]
    if date_from:
        conditions.append(SalesOrder.occurred_on >= date_from)
    if date_to:
        conditions.append(SalesOrder.occurred_on <= date_to)
    if channel_id:
        conditions.append(SalesOrder.sales_channel_id == channel_id)
    if product_id:
        conditions.append(SalesOrder.lines.any(product_id=product_id))
    if status_filter:
        conditions.append(SalesOrder.status == status_filter)
    if q and q.strip():
        pattern = f"%{_escape_like(q.strip())}%"
        conditions.append(
            or_(
                SalesOrder.order_number.ilike(pattern, escape="\\"),
                SalesOrder.customer.ilike(pattern, escape="\\"),
            )
        )
    total = session.scalar(select(func.count()).select_from(SalesOrder).where(*conditions)) or 0
    orders = list(
        session.scalars(
            select(SalesOrder)
            .where(*conditions)
            .order_by(SalesOrder.occurred_on.desc(), SalesOrder.created_at.desc())
            .limit(page.limit)
            .offset(page.offset)
        )
    )
    return Page[OrderResponse](
        items=_responses(session, business, orders),
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=OrderResponse,
    summary="Record a sales order",
)
def create_order(
    body: OrderRequest, business: ManagedBusiness, user: CurrentUser, session: DbSession
) -> OrderResponse:
    order = service.create_order(session, business, user, body)
    return _one(session, business, order)


@router.get("/{order_id}", response_model=OrderResponse, summary="Get a sales order")
def get_order(order_id: uuid.UUID, business: CurrentBusiness, session: DbSession) -> OrderResponse:
    return _responses(
        session, business, [get_item(session, SalesOrder, business.id, order_id, "sales order")]
    )[0]


@router.put(
    "/{order_id}",
    response_model=OrderResponse,
    summary="Change a sales order (its transactions follow)",
)
def update_order(
    order_id: uuid.UUID,
    body: UpdateOrderRequest,
    business: ManagedBusiness,
    user: CurrentUser,
    session: DbSession,
) -> OrderResponse:
    order = get_item(session, SalesOrder, business.id, order_id, "sales order")
    service.update_order(session, business, user, order, body)
    return _one(session, business, order)


@router.post("/{order_id}/cancel", response_model=OrderResponse, summary="Cancel a sales order")
def cancel_order(
    order_id: uuid.UUID,
    body: CancelRequest,
    business: ManagedBusiness,
    user: CurrentUser,
    session: DbSession,
) -> OrderResponse:
    order = get_item(session, SalesOrder, business.id, order_id, "sales order")
    service.cancel_order(session, business, user, order, body.version)
    return _one(session, business, order)


@router.post(
    "/{order_id}/refunds",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Refund part of an order",
)
def refund_order(
    order_id: uuid.UUID,
    body: RefundRequest,
    business: ManagedBusiness,
    user: CurrentUser,
    session: DbSession,
) -> OrderResponse:
    order = get_item(session, SalesOrder, business.id, order_id, "sales order")
    service.refund(session, business, user, order, body)
    return _one(session, business, order)
