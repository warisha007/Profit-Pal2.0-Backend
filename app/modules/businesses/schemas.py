import re
import uuid
from datetime import date, datetime
from typing import Annotated

from pydantic import AfterValidator, Field

from app.modules.businesses.models import BusinessType, CurrencyDisplay
from app.modules.reference.data import is_country, is_timezone
from app.shared.currencies import is_currency
from app.shared.money import AmountInput, PercentInput
from app.shared.schemas import ApiSchema, ItemName, ListItemResponse, RequestSchema
from app.shared.text import PrintableText

_LOCALE_PATTERN = re.compile(r"[a-z]{2,3}(-[A-Z][a-z]{3})?(-([A-Z]{2}|\d{3}))?")


def _country(value: str) -> str:
    value = value.upper()
    if not is_country(value):
        raise ValueError("must be an ISO 3166 country code, e.g. PK")
    return value


def _currency(value: str) -> str:
    value = value.upper()
    if not is_currency(value):
        raise ValueError("must be an ISO 4217 currency code, e.g. PKR")
    return value


def _timezone(value: str) -> str:
    if not is_timezone(value):
        raise ValueError("must be an IANA timezone, e.g. Asia/Karachi")
    return value


def _locale(value: str) -> str:
    if not _LOCALE_PATTERN.fullmatch(value):
        raise ValueError("must be a locale such as en-PK")
    return value


BusinessName = Annotated[PrintableText, Field(min_length=2, max_length=160)]
CountryCode = Annotated[str, AfterValidator(_country)]
CurrencyCode = Annotated[str, AfterValidator(_currency)]
Timezone = Annotated[str, AfterValidator(_timezone)]
NumberLocale = Annotated[str, AfterValidator(_locale)]
FiscalMonth = Annotated[int, Field(ge=1, le=12)]


class CreateBusinessRequest(RequestSchema):
    name: BusinessName
    business_type: BusinessType
    country_code: CountryCode
    timezone: Timezone
    base_currency: CurrencyCode
    fiscal_year_start_month: FiscalMonth
    number_locale: NumberLocale | None = None  # defaults from the country
    currency_display: CurrencyDisplay = CurrencyDisplay.SYMBOL


class UpdateBusinessRequest(RequestSchema):
    """Partial update. `null` clears the opening balance; other fields ignore `null`."""

    name: BusinessName | None = None
    business_type: BusinessType | None = None
    country_code: CountryCode | None = None
    timezone: Timezone | None = None
    base_currency: CurrencyCode | None = None
    fiscal_year_start_month: FiscalMonth | None = None
    number_locale: NumberLocale | None = None
    currency_display: CurrencyDisplay | None = None
    opening_cash_balance: AmountInput | None = None
    opening_balance_date: date | None = None


class BusinessResponse(ApiSchema):
    id: uuid.UUID
    name: str
    business_type: BusinessType
    country_code: str
    timezone: str
    base_currency: str
    currency_decimals: int
    currency_locked: bool  # true once transactions exist: amounts are never converted
    fiscal_year_start_month: int
    number_locale: str
    currency_display: CurrencyDisplay
    opening_cash_balance: str | None
    opening_balance_date: date | None
    onboarding_completed: bool
    created_at: datetime


class TaxRateResponse(ListItemResponse):
    rate: str


class CreateTaxRateRequest(RequestSchema):
    name: ItemName
    rate: PercentInput


class UpdateTaxRateRequest(RequestSchema):
    name: ItemName | None = None
    rate: PercentInput | None = None
    archived: bool | None = None
