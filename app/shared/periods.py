"""Reporting periods in a business's own calendar.

Every period boundary uses the business's timezone and fiscal-year start month. Periods are
half-open ranges [start, end): local dates for date columns, and UTC instants (via `utc_bounds`)
for timestamp columns. zoneinfo handles daylight-saving changes.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from enum import StrEnum
from zoneinfo import ZoneInfo


class PeriodKind(StrEnum):
    MONTH = "month"
    QUARTER = "quarter"
    FISCAL_YEAR = "fiscal_year"


@dataclass(frozen=True, slots=True)
class Period:
    kind: PeriodKind
    start: date  # first day, inclusive
    end: date  # first day after the period, exclusive

    def utc_bounds(self, timezone: ZoneInfo) -> tuple[datetime, datetime]:
        def to_utc(day: date) -> datetime:
            return datetime.combine(day, time.min, tzinfo=timezone).astimezone(UTC)

        return to_utc(self.start), to_utc(self.end)


def add_months(first_of_month: date, months: int) -> date:
    years, month_index = divmod(first_of_month.month - 1 + months, 12)
    return date(first_of_month.year + years, month_index + 1, 1)


def fiscal_year_start(day: date, start_month: int) -> date:
    year = day.year if day.month >= start_month else day.year - 1
    return date(year, start_month, 1)


def period_containing(kind: PeriodKind, day: date, *, fiscal_year_start_month: int) -> Period:
    if kind is PeriodKind.MONTH:
        start = day.replace(day=1)
        return Period(kind, start, add_months(start, 1))

    year_start = fiscal_year_start(day, fiscal_year_start_month)
    if kind is PeriodKind.FISCAL_YEAR:
        return Period(kind, year_start, add_months(year_start, 12))

    months_into_year = (day.year - year_start.year) * 12 + day.month - year_start.month
    start = add_months(year_start, months_into_year // 3 * 3)
    return Period(kind, start, add_months(start, 3))


def local_today(timezone: ZoneInfo, now: datetime | None = None) -> date:
    return (now or datetime.now(UTC)).astimezone(timezone).date()
