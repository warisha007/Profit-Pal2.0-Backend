"""Saved what-if scenarios (assumptions only; results are always recalculated) and budgets."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base, BusinessRow, TimestampMixin
from app.shared.money import money_column


class Scenario(BusinessRow, TimestampMixin, Base):
    __tablename__ = "scenarios"

    name: Mapped[str] = mapped_column(String(120))
    date_from: Mapped[date]  # the actual period the scenario is applied to
    date_to: Mapped[date]
    assumptions: Mapped[dict[str, Any]] = mapped_column(JSONB)  # validated by Assumptions
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Budget(BusinessRow, TimestampMixin, Base):
    """The planned amount for one category in one month."""

    __tablename__ = "budgets"
    __table_args__ = (
        UniqueConstraint("business_id", "category_id", "month", name="uq_budgets_category_month"),
    )

    category_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("categories.id", ondelete="RESTRICT"))
    month: Mapped[date]  # the first day of the month
    amount: Mapped[Decimal] = mapped_column(money_column())
    updated_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
