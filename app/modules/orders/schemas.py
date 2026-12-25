import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated

from pydantic import Field

from app.modules.orders.models import OrderStatus
from app.shared.money import AmountInput, NonNegativeAmountInput
from app.shared.schemas import ApiSchema, RequestSchema
from app.shared.text import PrintableText

MAX_LINES = 100
OrderNumber = Annotated[PrintableText, Field(min_length=1, max_length=60)]
Customer = Annotated[PrintableText, Field(min_length=1, max_length=160)]
Quantity = Annotated[AmountInput, Field(gt=0)]
PositiveAmount = Annotated[AmountInput, Field(gt=0)]


class OrderPayment(StrEnum):
    PAID = "paid"
    UNPAID = "unpaid"


class OrderLineInput(RequestSchema):
    product_id: uuid.UUID
    quantity: Quantity
    unit_price: NonNegativeAmountInput
    discount: NonNegativeAmountInput | None = None  # for the whole line


class OrderRequest(RequestSchema):
    """Amounts include tax when `taxRateId` is set (the tax is inside them)."""

    order_number: OrderNumber
    occurred_on: date
    sales_channel_id: uuid.UUID | None = None
    customer: Customer | None = None
    payment_status: OrderPayment = OrderPayment.PAID
    due_on: date | None = None
    tax_rate_id: uuid.UUID | None = None
    shipping_charged: NonNegativeAmountInput | None = None
    shipping_cost: NonNegativeAmountInput | None = None
    fee: NonNegativeAmountInput | None = None
    lines: list[OrderLineInput] = Field(min_length=1, max_length=MAX_LINES)


class UpdateOrderRequest(OrderRequest):
    version: int = Field(ge=1)


class CancelRequest(RequestSchema):
    version: int = Field(ge=1)


class RefundRequest(RequestSchema):
    occurred_on: date
    amount: PositiveAmount
    product_id: uuid.UUID | None = None
    quantity: Quantity | None = None  # units returned


class OrderLineResponse(ApiSchema):
    product_id: uuid.UUID
    product_name: str
    quantity: str
    unit_price: str
    discount: str | None
    total: str  # quantity x unit price - discount


class OrderResponse(ApiSchema):
    id: uuid.UUID
    order_number: str
    occurred_on: date
    sales_channel_id: uuid.UUID | None
    customer: str | None
    payment_status: OrderPayment
    due_on: date | None
    tax_rate_id: uuid.UUID | None
    shipping_charged: str | None
    shipping_cost: str | None
    fee: str | None
    status: OrderStatus
    lines: list[OrderLineResponse]
    goods_total: str  # lines after discounts
    refunds_total: str
    version: int
    created_at: datetime
    updated_at: datetime
