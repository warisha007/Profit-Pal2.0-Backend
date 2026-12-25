"""What the business sells: products and sales channels (product mode); services, clients and
projects (service mode)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import CheckConstraint, ForeignKey, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.engine.models import ComponentKind
from app.infrastructure.database.base import (
    Base,
    BusinessListItem,
    BusinessRow,
    active_name_index,
    string_enum,
)
from app.shared.money import money_column


class BillingPattern(StrEnum):
    HOURLY = "hourly"
    FIXED = "fixed"
    RETAINER = "retainer"
    MILESTONE = "milestone"


class Product(BusinessListItem, Base):
    __tablename__ = "products"
    __table_args__ = (
        active_name_index("products"),
        CheckConstraint("unit_cost >= 0", name="unit_cost_not_negative"),
        CheckConstraint("selling_price >= 0", name="selling_price_not_negative"),
    )

    # COGS per unit; the sum of `components` when there are any (kept in step by the API).
    unit_cost: Mapped[Decimal] = mapped_column(money_column())
    selling_price: Mapped[Decimal | None] = mapped_column(money_column())

    components: Mapped[list[ProductCostComponent]] = relationship(
        order_by="ProductCostComponent.position", cascade="all, delete-orphan", lazy="selectin"
    )


class ProductCostComponent(BusinessRow, Base):
    """One part of a product's unit cost (materials, labour, packaging, ...), per unit."""

    __tablename__ = "product_cost_components"
    __table_args__ = (CheckConstraint("amount >= 0", name="amount_not_negative"),)

    product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[ComponentKind] = mapped_column(string_enum(ComponentKind))
    amount: Mapped[Decimal] = mapped_column(money_column())
    position: Mapped[int] = mapped_column(Integer)


class SalesChannel(BusinessListItem, Base):
    __tablename__ = "sales_channels"
    __table_args__ = (
        active_name_index("sales_channels"),
        CheckConstraint("fee_percent >= 0 AND fee_percent <= 100", name="fee_percent_range"),
        CheckConstraint("fee_fixed >= 0", name="fee_fixed_not_negative"),
    )

    # The channel's usual fee, for planned margins only (actual fees are transactions).
    fee_percent: Mapped[Decimal | None] = mapped_column(Numeric(6, 3))
    fee_fixed: Mapped[Decimal | None] = mapped_column(money_column())  # per order


class Service(BusinessListItem, Base):
    __tablename__ = "services"
    __table_args__ = (
        active_name_index("services"),
        CheckConstraint("default_rate >= 0", name="default_rate_not_negative"),
        CheckConstraint(
            "direct_cost_percent >= 0 AND direct_cost_percent <= 100", name="direct_cost_range"
        ),
    )

    billing_pattern: Mapped[BillingPattern] = mapped_column(string_enum(BillingPattern))
    default_rate: Mapped[Decimal | None] = mapped_column(money_column())
    direct_cost_percent: Mapped[Decimal | None] = mapped_column(Numeric(6, 3))


class Client(BusinessListItem, Base):
    __tablename__ = "clients"
    __table_args__ = (active_name_index("clients"),)


class Project(BusinessListItem, Base):
    __tablename__ = "projects"
    __table_args__ = (active_name_index("projects"),)

    client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("clients.id", ondelete="RESTRICT")
    )
    headcount: Mapped[int | None] = mapped_column(Integer)  # team size, for overhead allocation
