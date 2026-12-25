from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from pydantic import TypeAdapter, ValidationError

from app.core.exceptions import UnprocessableError
from app.shared.currencies import currency_decimals
from app.shared.money import AmountInput, PercentInput, check_amount, format_amount
from app.shared.periods import PeriodKind, local_today, period_containing

amount = TypeAdapter(AmountInput)
percent = TypeAdapter(PercentInput)


@pytest.mark.parametrize(
    ("raw", "expected"), [("1250.50", "1250.50"), ("-75", "-75"), (100, "100")]
)
def test_amounts_parse_from_strings(raw: object, expected: str) -> None:
    assert amount.validate_python(raw) == Decimal(expected)


@pytest.mark.parametrize("raw", [10.5, True, "1e3", "12.3456", "1,250", "", "abc", None])
def test_lossy_or_malformed_amounts_are_rejected(raw: object) -> None:
    with pytest.raises(ValidationError):
        amount.validate_python(raw)


@pytest.mark.parametrize(
    ("currency", "value", "ok"),
    [
        ("PKR", "10.50", True),
        ("PKR", "10.505", False),
        ("JPY", "1500", True),
        ("JPY", "1500.0", True),  # trailing zeros are not real decimals
        ("JPY", "1500.5", False),
        ("KWD", "1.005", True),
    ],
)
def test_amount_decimals_follow_the_currency(currency: str, value: str, ok: bool) -> None:
    if ok:
        check_amount(Decimal(value), currency, "amount")
    else:
        with pytest.raises(UnprocessableError):
            check_amount(Decimal(value), currency, "amount")


def test_amounts_are_formatted_with_the_currency_decimals() -> None:
    assert format_amount(Decimal("1250.500"), "PKR") == "1250.50"
    assert format_amount(Decimal("1500.000"), "JPY") == "1500"
    assert format_amount(Decimal("1.005"), "KWD") == "1.005"
    assert format_amount(None, "PKR") is None
    assert (currency_decimals("PKR"), currency_decimals("JPY"), currency_decimals("KWD")) == (
        2,
        0,
        3,
    )


def test_percentages_are_bounded() -> None:
    assert percent.validate_python("17.5") == Decimal("17.5")
    for bad in ("101", "-1", 17.5):
        with pytest.raises(ValidationError):
            percent.validate_python(bad)


def test_fiscal_periods_follow_the_start_month() -> None:
    day = date(2026, 3, 15)
    year = period_containing(PeriodKind.FISCAL_YEAR, day, fiscal_year_start_month=7)
    assert (year.start, year.end) == (date(2025, 7, 1), date(2026, 7, 1))
    quarter = period_containing(PeriodKind.QUARTER, day, fiscal_year_start_month=7)
    assert (quarter.start, quarter.end) == (date(2026, 1, 1), date(2026, 4, 1))
    month = period_containing(PeriodKind.MONTH, day, fiscal_year_start_month=7)
    assert (month.start, month.end) == (date(2026, 3, 1), date(2026, 4, 1))
    january = period_containing(PeriodKind.QUARTER, date(2026, 12, 31), fiscal_year_start_month=1)
    assert (january.start, january.end) == (date(2026, 10, 1), date(2027, 1, 1))


def test_period_bounds_use_the_business_timezone_across_dst() -> None:
    march = period_containing(PeriodKind.MONTH, date(2026, 3, 10), fiscal_year_start_month=1)
    start, end = march.utc_bounds(ZoneInfo("America/New_York"))
    assert start == datetime(2026, 3, 1, 5, tzinfo=UTC)  # EST, UTC-5
    assert end == datetime(2026, 4, 1, 4, tzinfo=UTC)  # EDT, UTC-4
    july = period_containing(PeriodKind.FISCAL_YEAR, date(2026, 8, 1), fiscal_year_start_month=7)
    assert july.utc_bounds(ZoneInfo("Asia/Karachi"))[0] == datetime(2026, 6, 30, 19, tzinfo=UTC)


def test_today_is_the_business_local_date() -> None:
    late_utc = datetime(2026, 6, 30, 20, tzinfo=UTC)  # already July 1 in Karachi
    assert local_today(ZoneInfo("Asia/Karachi"), late_utc) == date(2026, 7, 1)
    assert local_today(ZoneInfo("America/New_York"), late_utc) == date(2026, 6, 30)
