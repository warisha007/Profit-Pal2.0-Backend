"""Drill-down descriptors (transaction filters that list exactly a metric's records) and trends
(the same figures per week or month). Uses the lines and rules of calculate.py."""

import calendar
from collections.abc import Iterable
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from app.engine.calculate import (
    ZERO,
    Ctx,
    Entry,
    _cash_amount,
    _cash_date,
    _is_contra,
    _is_cost,
    _is_operating_cost,
    _is_sale,
    _totals,
    behaviour,
)
from app.engine.models import Behaviour, Kind, Role, Unit

ACCRUAL, CASH, OWED, OVERDUE = "accrual", "cash", "owed", "overdue"


def _filters(
    ctx: Ctx, entries: Iterable[Entry], mode: str, since: date | None = None
) -> dict[str, str]:
    """Filters that list exactly `entries`: their categories plus the date rule they were chosen
    by. Empty when the records can't be listed exactly (a line without a category id)."""
    picked = list(entries)
    ids = {e.line.category_id for e in picked}
    if not picked or None in ids:
        return {}
    data = ctx.data
    base = {"categoryId": ",".join(sorted(str(i) for i in ids)), "status": "posted"}
    if mode == ACCRUAL:
        return {**base, "dateFrom": data.date_from.isoformat(), "dateTo": data.date_to.isoformat()}
    if mode == CASH:
        start = since or data.date_from
        return {**base, "paidFrom": start.isoformat(), "paidTo": data.date_to.isoformat()}
    owed = {**base, "owedOn": data.date_to.isoformat()}
    return {**owed, "payment": "overdue"} if mode == OVERDUE else owed


def drilldowns(ctx: Ctx) -> dict[str, dict[str, str]]:
    """Metric key -> transaction filters reproducing exactly the records behind it."""
    p, data = ctx.period, ctx.data
    sales = [e for e in p if _is_sale(e.line)]
    discounts = [e for e in p if e.line.role is Role.DISCOUNT]
    refunds = [e for e in p if e.line.role is Role.REFUND]
    revenue = [*sales, *discounts, *refunds]
    operating = [e for e in p if _is_operating_cost(e.line)]
    cogs = [e for e in operating if e.line.kind is Kind.COST_OF_SALES]
    opex = [e for e in operating if e.line.kind is Kind.EXPENSE]
    other = [e for e in p if e.line.kind is Kind.INCOME and e.line.role is Role.OTHER_INCOME]
    interest = [e for e in p if _is_cost(e.line) and e.line.role is Role.INTEREST]
    tax = [e for e in p if _is_cost(e.line) and e.line.role is Role.INCOME_TAX]
    moved = [
        e
        for e in ctx.entries
        if data.date_from <= _cash_date(e.line) <= data.date_to and _cash_amount(e)
    ]
    opening = data.opening_date or date.min
    since_opening = [
        e for e in ctx.entries if opening <= _cash_date(e.line) <= data.date_to and _cash_amount(e)
    ]
    owed = [
        e
        for e in ctx.entries
        if e.line.occurred_on <= data.date_to
        and e.outstanding > 0
        and e.line.role not in {Role.DISCOUNT, Role.DEPRECIATION}
    ]
    owed_to_us = [e for e in owed if e.line.kind is Kind.INCOME and not _is_contra(e.line)]
    overdue = [e for e in owed_to_us if e.line.due_on is not None and e.line.due_on < data.today]

    def f(entries: Iterable[Entry], mode: str = ACCRUAL) -> dict[str, str]:
        return _filters(ctx, entries, mode)

    result = {
        "gross_sales": f(sales),
        "orders": f(sales),
        "aov": f(sales),
        "discounts": f(discounts),
        "refunds": f(refunds),
        "net_revenue": f(revenue),
        "cogs": f(cogs),
        "operating_expenses": f(opex),
        "variable_costs": f(e for e in operating if behaviour(e.line) is Behaviour.VARIABLE),
        "fixed_costs": f(e for e in operating if behaviour(e.line) is Behaviour.FIXED),
        "rent": f(e for e in operating if e.line.role is Role.RENT),
        "salaries": f(e for e in operating if e.line.role is Role.SALARIES),
        "gross_profit": f([*revenue, *cogs]),
        "contribution": f(
            [*revenue, *(e for e in operating if behaviour(e.line) is Behaviour.VARIABLE)]
        ),
        "operating_profit": f([*revenue, *operating]),
        "ebitda": f([*revenue, *operating]),
        "other_income": f(other),
        "income_tax": f(tax),
        "profit_before_tax": f([*revenue, *operating, *interest, *other]),
        "net_profit": f([*revenue, *operating, *interest, *other, *tax]),
        "cash_in": f((e for e in moved if _cash_amount(e) > 0), CASH),
        "cash_out": f((e for e in moved if _cash_amount(e) < 0), CASH),
        "net_cash_movement": f(moved, CASH),
        "cash_balance": _filters(ctx, since_opening, CASH, since=opening)
        if data.opening_cash is not None and data.opening_date
        else {},
        "receivables": f(owed_to_us, OWED),
        "receivables_overdue": f(overdue, OVERDUE),
        "payables": f([e for e in owed if e not in owed_to_us], OWED),
    }
    return {key: value for key, value in result.items() if value}


# --- Trends -------------------------------------------------------------------------------


class Granularity(StrEnum):
    WEEK = "week"
    MONTH = "month"


class Bucket(BaseModel):
    model_config = ConfigDict(frozen=True)

    date_from: date
    date_to: date
    label: str
    values: dict[str, Decimal]


TREND_KEYS = (
    "net_revenue",
    "cogs",
    "gross_profit",
    "operating_expenses",
    "net_profit",
    "cash_in",
    "cash_out",
    "net_cash_movement",
)


def buckets(date_from: date, date_to: date, granularity: Granularity) -> list[tuple[date, date]]:
    """Back-to-back periods covering [date_from, date_to] exactly, cut at both ends: each day
    falls in exactly one bucket. Weeks start on Monday."""
    out: list[tuple[date, date]] = []
    start = date_from
    while start <= date_to:
        if granularity is Granularity.WEEK:
            end = start + timedelta(days=6 - start.weekday())
        else:
            end = start.replace(day=calendar.monthrange(start.year, start.month)[1])
        end = min(end, date_to)
        out.append((start, end))
        start = end + timedelta(days=1)
    return out


def _label(start: date, end: date, granularity: Granularity) -> str:
    if granularity is Granularity.MONTH:
        return start.strftime("%b %Y")
    return (
        f"{start.day} {start.strftime('%b')}"
        if start == end
        else f"{start.day} {start.strftime('%b')} to {end.day} {end.strftime('%b')}"
    )


def _money(ctx: Ctx, value: Decimal) -> Decimal:
    rounded = ctx.round(value, Unit.MONEY)
    return ZERO if rounded is None else rounded


def trends(ctx: Ctx, granularity: Granularity) -> list[Bucket]:
    """The headline figures per bucket, from lines loaded once. The buckets add up exactly to
    the period totals (dates are the business's local calendar dates)."""
    result = []
    for start, end in buckets(ctx.data.date_from, ctx.data.date_to, granularity):
        period = [e for e in ctx.period if start <= e.line.occurred_on <= end]
        t = _totals(period)
        moved = [e for e in ctx.entries if start <= _cash_date(e.line) <= end]
        cash_in = sum((_cash_amount(e) for e in moved if _cash_amount(e) > 0), ZERO)
        cash_out = -sum((_cash_amount(e) for e in moved if _cash_amount(e) < 0), ZERO)
        gross = t.net_revenue - t.cogs
        net = gross - t.opex - t.interest + t.other_income - t.income_tax
        raw = {
            "net_revenue": t.net_revenue,
            "cogs": t.cogs,
            "gross_profit": gross,
            "operating_expenses": t.opex,
            "net_profit": net,
            "cash_in": cash_in,
            "cash_out": cash_out,
            "net_cash_movement": cash_in - cash_out,
        }
        values = {k: _money(ctx, v) for k, v in raw.items()}
        result.append(
            Bucket(
                date_from=start, date_to=end, label=_label(start, end, granularity), values=values
            )
        )
    return result
