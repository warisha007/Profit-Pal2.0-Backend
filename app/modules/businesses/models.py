import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Numeric, SmallInteger, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.infrastructure.database.base import (
    Base,
    BusinessListItem,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
    active_name_index,
    string_enum,
)
from app.shared.money import money_column

if TYPE_CHECKING:
    from app.modules.users.models import User


class BusinessType(StrEnum):
    PRODUCT = "product"
    SERVICE = "service"


class CurrencyDisplay(StrEnum):
    """How the currency is shown next to amounts (Intl `currencyDisplay`). Display only."""

    SYMBOL = "symbol"
    NARROW_SYMBOL = "narrow_symbol"
    CODE = "code"
    NAME = "name"


class Business(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The workspace and tenant boundary. Each account owns exactly one business, and every
    piece of financial data belongs to one business."""

    __tablename__ = "businesses"

    # unique=True: one business per account. RESTRICT: deleting a user must never silently
    # cascade-delete financial records.
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), unique=True
    )
    name: Mapped[str] = mapped_column(String(160))
    business_type: Mapped[BusinessType] = mapped_column(string_enum(BusinessType))

    owner: Mapped[User] = relationship(back_populates="business")
    # Created together with the business by the setup API.
    profile: Mapped[BusinessProfile | None] = relationship(back_populates="business")


class BusinessProfile(TimestampMixin, Base):
    """Regional settings and setup state, one row per business."""

    __tablename__ = "business_profiles"
    __table_args__ = (
        CheckConstraint("country_code ~ '^[A-Z]{2}$'", name="country_code_format"),
        CheckConstraint("base_currency ~ '^[A-Z]{3}$'", name="base_currency_format"),
        CheckConstraint("fiscal_year_start_month BETWEEN 1 AND 12", name="fiscal_month_range"),
        CheckConstraint(
            "(opening_cash_balance IS NULL) = (opening_balance_date IS NULL)",
            name="opening_balance_complete",
        ),
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="RESTRICT"), primary_key=True
    )
    country_code: Mapped[str] = mapped_column(String(2))
    timezone: Mapped[str] = mapped_column(String(64))  # IANA name
    # ISO 4217 code. Display settings below never change it or any amount.
    base_currency: Mapped[str] = mapped_column(String(3))
    fiscal_year_start_month: Mapped[int] = mapped_column(SmallInteger)
    number_locale: Mapped[str] = mapped_column(String(35))  # BCP 47, e.g. en-PK
    currency_display: Mapped[CurrencyDisplay] = mapped_column(
        string_enum(CurrencyDisplay),
        default=CurrencyDisplay.SYMBOL,
        server_default=CurrencyDisplay.SYMBOL.value,
    )
    opening_cash_balance: Mapped[Decimal | None] = mapped_column(money_column())
    opening_balance_date: Mapped[date | None]
    onboarding_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    business: Mapped[Business] = relationship(back_populates="profile")


class TaxRate(BusinessListItem, Base):
    """A named tax line (e.g. GST 18%). Rates are entered by the business, never pre-filled."""

    __tablename__ = "tax_rates"
    __table_args__ = (
        active_name_index("tax_rates"),
        CheckConstraint("rate >= 0 AND rate <= 100", name="rate_range"),
    )

    rate: Mapped[Decimal] = mapped_column(Numeric(6, 3))  # percent
