"""Money rules for every module (see DATABASE.md).

- Amounts are exact decimals, never floats: requests send them as strings ("1250.50"),
  columns are NUMERIC(18, 3), Python uses Decimal.
- An amount may not have more decimals than its currency allows (PKR 2, JPY 0, KWD 3). Extra
  decimals are rejected, never rounded.
- The currency is an ISO code stored separately from how amounts are displayed, so changing
  the display format never touches an amount.
"""

import re
from decimal import Decimal
from typing import Annotated, overload

from pydantic import BeforeValidator, Field
from sqlalchemy import Numeric

from app.core.exceptions import UnprocessableError
from app.shared.currencies import currency_decimals

AMOUNT_PRECISION = 18
AMOUNT_SCALE = 3
_AMOUNT_PATTERN = re.compile(r"-?\d{1,15}(\.\d{1,3})?")
_PERCENT_PATTERN = re.compile(r"\d{1,3}(\.\d{1,3})?")


def money_column() -> Numeric[Decimal]:
    return Numeric(AMOUNT_PRECISION, AMOUNT_SCALE)


def _parse_amount(value: object) -> Decimal:
    # Floats are rejected outright: 0.1 + 0.2 style errors must never reach the ledger.
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not _AMOUNT_PATTERN.fullmatch(value.strip()):
        raise ValueError('must be a decimal number sent as a string, such as "1250.50"')
    return Decimal(value.strip())


def _parse_percent(value: object) -> Decimal:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not _PERCENT_PATTERN.fullmatch(value.strip()):
        raise ValueError('must be a percentage sent as a string, such as "17.5"')
    percent = Decimal(value.strip())
    if percent > 100:
        raise ValueError("must be between 0 and 100")
    return percent


AmountInput = Annotated[Decimal, BeforeValidator(_parse_amount)]
# Prices, costs and rates; balances (e.g. an overdrawn opening balance) may be negative.
NonNegativeAmountInput = Annotated[Decimal, BeforeValidator(_parse_amount), Field(ge=0)]
PercentInput = Annotated[Decimal, BeforeValidator(_parse_percent)]


def decimal_places(amount: Decimal) -> int:
    exponent = amount.normalize().as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def fits_currency(amount: Decimal, currency: str) -> bool:
    return decimal_places(amount) <= currency_decimals(currency)


def check_amount(amount: Decimal | None, currency: str, field: str) -> None:
    """Rejects (422) an amount with more decimals than `currency` allows."""
    if amount is None or fits_currency(amount, currency):
        return
    places = currency_decimals(currency)
    message = f"{currency} amounts can have at most {places} decimal places"
    raise UnprocessableError(
        message, details=[{"field": field, "message": message, "type": "currency_decimals"}]
    )


@overload
def format_amount(amount: Decimal, currency: str) -> str: ...
@overload
def format_amount(amount: None, currency: str) -> None: ...
@overload
def format_amount(amount: Decimal | None, currency: str) -> str | None: ...
def format_amount(amount: Decimal | None, currency: str) -> str | None:
    """Amount as a string with exactly the currency's decimals, for API responses."""
    if amount is None:
        return None
    return str(amount.quantize(Decimal(1).scaleb(-currency_decimals(currency))))


def format_percent(value: Decimal | None) -> str | None:
    return None if value is None else f"{value.normalize():f}"
