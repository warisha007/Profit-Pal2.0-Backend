"""Sales orders (product mode). Posting an order creates its transactions, so the ledger stays
the one source the calculation engine reads; each transaction points back to its order."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Numeric, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.infrastructure.database.base import Base, BusinessRow, TimestampMixin, string_enum
from app.modules.transactions.models import PaymentStatus
from app.shared.money import money_column


class OrderStatus(StrEnum):
    POSTED = "posted"
    CANCELLED = "cancelled"


class SalesOrder(BusinessRow, TimestampMixin, Base):
    __tablename__ = "sales_orders"
    __table_args__ = (
        Index(
            "uq_sales_orders_number",
            "business_id",
            text("lower(order_number)"),
            unique=True,
            postgresql_where=text("status = 'posted'"),
        ),
        Index("ix_sales_orders_business_date", "business_id", "occurred_on"),
    )

    order_number: Mapped[str] = mapped_column(String(60))
    occurred_on: Mapped[date]
    sales_channel_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_channels.id", ondelete="RESTRICT")
    )
    customer: Mapped[str | None] = mapped_column(String(160))
    payment_status: Mapped[PaymentStatus] = mapped_column(string_enum(PaymentStatus))
    due_on: Mapped[date | None]
    tax_rate_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tax_rates.id", ondelete="RESTRICT")
    )
    shipping_charged: Mapped[Decimal | None] = mapped_column(money_column())  # paid by customer
    shipping_cost: Mapped[Decimal | None] = mapped_column(money_column())  # paid by the business
    fee: Mapped[Decimal | None] = mapped_column(money_column())  # platform / payment fee
    status: Mapped[OrderStatus] = mapped_column(string_enum(OrderStatus))
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    version: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))

    lines: Mapped[list[SalesOrderLine]] = relationship(
        order_by="SalesOrderLine.position", cascade="all, delete-orphan", lazy="selectin"
    )


class SalesOrderLine(BusinessRow, Base):
    __tablename__ = "sales_order_lines"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("unit_price >= 0", name="unit_price_not_negative"),
        CheckConstraint("discount >= 0", name="discount_not_negative"),
    )

    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_orders.id", ondelete="CASCADE"), index=True
    )
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    quantity: Mapped[Decimal] = mapped_column(Numeric(14, 3))
    unit_price: Mapped[Decimal] = mapped_column(money_column())
    discount: Mapped[Decimal | None] = mapped_column(money_column())  # for the whole line
    position: Mapped[int] = mapped_column(Integer)
