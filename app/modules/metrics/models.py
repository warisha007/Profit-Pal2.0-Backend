import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base, BusinessRow, TimestampMixin
from app.shared.money import money_column


class BalanceCheck(BusinessRow, TimestampMixin, Base):
    """The real bank/cash balance on a date, entered by the user to reconcile the calculated one."""

    __tablename__ = "balance_checks"
    __table_args__ = (Index("ix_balance_checks_business_checked", "business_id", "checked_on"),)

    checked_on: Mapped[date]
    balance: Mapped[Decimal] = mapped_column(money_column())
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
