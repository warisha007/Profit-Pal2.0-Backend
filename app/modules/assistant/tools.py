# ruff: noqa: E501, RUF001
"""The only tools the assistant can use. Each reads calculated figures from the engine for the
caller's business and returns facts: labelled values with their period and the transaction
filters that list the records behind them. The language model never computes anything."""

import calendar
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy.orm import Session

from app.engine import Report
from app.modules.businesses.models import Business
from app.modules.businesses.service import require_profile
from app.modules.metrics import service as metrics


class Intent(StrEnum):
    PNL = "pnl"  # revenue, costs, profit for a period
    COMPARE = "compare"  # a period against the one before
    OVERDUE = "overdue"  # who owes money, overdue invoices
    CASH = "cash"  # cash in, out, balance
    TOP_ITEMS = "top_items"  # best/worst products, projects, clients, services
    HELP = "help"  # not something the tools can answer


@dataclass(frozen=True, slots=True)
class Period:
    start: date
    end: date
    label: str  # e.g. "November 2026"


@dataclass(slots=True)
class Fact:
    label: str
    value: Decimal | None
    unit: str  # "money" | "percent" | "count"
    period: str
    filters: dict[str, str] = field(default_factory=dict)

    def shown(self, currency: str) -> str:
        if self.value is None:
            return "not available"
        if self.unit == "money":
            return f"{currency} {self.value:,.2f}"
        if self.unit == "percent":
            return f"{self.value}%"
        return f"{self.value:,}"

    def as_dict(self, currency: str) -> dict[str, Any]:
        return {
            "label": self.label,
            "value": None if self.value is None else str(self.value),
            "shown": self.shown(currency),
            "unit": self.unit,
            "period": self.period,
            "filters": self.filters,
        }


@dataclass(slots=True)
class ToolResult:
    facts: list[Fact]
    sentences: list[str]  # the template answer, built from the facts only
    limitations: list[str]
    period: Period


MONTHS = {name.lower(): number for number, name in enumerate(calendar.month_name) if name}
MONTHS |= {name.lower(): number for number, name in enumerate(calendar.month_abbr) if name}


def _month(year: int, month: int) -> Period:
    end = date(year, month, calendar.monthrange(year, month)[1])
    return Period(date(year, month, 1), end, f"{calendar.month_name[month]} {year}")


def parse_period(text: str, today: date, fy_start_month: int) -> Period:
    """The period a question asks about (default: this month to date)."""
    t = text.lower()
    if "today" in t:
        return Period(today, today, "today")
    if "yesterday" in t:
        day = today - timedelta(days=1)
        return Period(day, day, "yesterday")
    if "last week" in t:
        monday = today - timedelta(days=today.weekday() + 7)
        return Period(monday, monday + timedelta(days=6), "last week")
    if "this week" in t or "week" in t:
        monday = today - timedelta(days=today.weekday())
        return Period(monday, today, "this week")
    if "last month" in t or "previous month" in t:
        first = today.replace(day=1) - timedelta(days=1)
        return _month(first.year, first.month)
    if "last year" in t or "previous year" in t:
        start_year = (today.year if today.month >= fy_start_month else today.year - 1) - 1
        return _fiscal(start_year, fy_start_month)
    if "this year" in t or "year" in t:
        start_year = today.year if today.month >= fy_start_month else today.year - 1
        fy = _fiscal(start_year, fy_start_month)
        return Period(fy.start, today, fy.label + " so far")
    for word in re.findall(r"[a-z]+", t):
        if word in MONTHS and len(word) >= 3:
            month = MONTHS[word]
            year = today.year if month <= today.month else today.year - 1
            return _month(year, month)
    return Period(today.replace(day=1), today, "this month so far")


def _fiscal(start_year: int, start_month: int) -> Period:
    start = date(start_year, start_month, 1)
    end = date(start_year + 1, start_month, 1) - timedelta(days=1)
    return Period(start, end, f"the fiscal year {start:%b %Y}–{end:%b %Y}")


def previous(period: Period) -> Period:
    days = (period.end - period.start).days + 1
    end = period.start - timedelta(days=1)
    return Period(end - timedelta(days=days - 1), end, "the period before")


def _m(report: Report, key: str) -> Any:
    return next(m for m in report.metrics if m.key == key)


def _fact(report: Report, key: str, period: Period, label: str | None = None) -> Fact:
    metric = _m(report, key)
    unit = {"money": "money", "percent": "percent"}.get(metric.unit.value, "count")
    return Fact(label or metric.label, metric.value, unit, period.label, dict(metric.drilldown))


def _limitations(report: Report) -> list[str]:
    notes = [f"{c.label}: {c.message}" for c in report.data_quality.checks if not c.passed]
    if any(m.key == "net_profit" and m.estimate for m in report.metrics):
        notes.insert(0, "Net profit is an estimate until your data passes the checks.")
    return notes


class Tools:
    """Approved tools, bound to one business (taken from the signed-in user, never the prompt)."""

    def __init__(self, session: Session, business: Business, today: date) -> None:
        self.session, self.business, self.today = session, business, today
        self.currency = require_profile(business).base_currency

    def money(self, value: Decimal | None) -> str:
        return "not available" if value is None else f"{self.currency} {value:,.2f}"

    def report(self, period: Period) -> Report:
        return metrics.report(self.session, self.business, period.start, period.end)

    def pnl(self, period: Period) -> ToolResult:
        r = self.report(period)
        keys = [
            "net_revenue",
            "cogs",
            "gross_profit",
            "operating_expenses",
            "net_profit",
            "net_margin",
        ]
        facts = [_fact(r, k, period) for k in keys]
        # A ratio has no records of its own: its evidence is the records of the profit it divides.
        facts[-1].filters = facts[-1].filters or dict(_m(r, "net_profit").drilldown)
        profit = _m(r, "net_profit")
        word = "a loss of" if (profit.value or 0) < 0 else "a net profit of"
        sentences = [
            f"For {period.label} you had {self.money(_m(r, 'net_revenue').value)} of revenue.",
            f"Cost of sales was {self.money(_m(r, 'cogs').value)} and operating expenses {self.money(_m(r, 'operating_expenses').value)}.",
            f"That leaves {word} {self.money(abs(profit.value) if profit.value is not None else None)}"
            + (
                f", a net margin of {_m(r, 'net_margin').value}%."
                if _m(r, "net_margin").value is not None
                else "."
            ),
        ]
        return ToolResult(facts, sentences, _limitations(r), period)

    def compare(self, period: Period) -> ToolResult:
        before = previous(period)
        now, then = self.report(period), self.report(before)
        facts, sentences = [], []
        for key in ("net_revenue", "operating_expenses", "net_profit"):
            a, b = _m(now, key), _m(then, key)
            facts += [
                _fact(now, key, period, f"{a.label}, {period.label}"),
                _fact(then, key, before, f"{a.label}, {_span(before)}"),
            ]
            if a.value is not None and b.value is not None and b.value > 0:
                change = ((a.value - b.value) / b.value * 100).quantize(Decimal("0.1"))
                facts.append(
                    Fact(
                        f"{a.label} change", change, "percent", f"{period.label} vs {_span(before)}"
                    )
                )
                sentences.append(
                    f"{a.label} was {self.money(a.value)} in {period.label} against {self.money(b.value)} in {_span(before)} ({'up' if change >= 0 else 'down'} {abs(change)}%)."
                )
            else:
                sentences.append(
                    f"{a.label} was {self.money(a.value)} in {period.label} against {self.money(b.value)} in {_span(before)}."
                )
        return ToolResult(facts, sentences, _limitations(now), period)

    def overdue(self) -> ToolResult:
        period = Period(self.today.replace(day=1), self.today, "today")
        r = self.report(period)
        overdue, owed = _m(r, "receivables_overdue"), _m(r, "receivables")
        facts = [
            Fact(
                "Overdue receivables",
                overdue.value,
                "money",
                "as of today",
                dict(overdue.drilldown),
            ),
            Fact("All receivables", owed.value, "money", "as of today", dict(owed.drilldown)),
        ]
        if not overdue.value:
            sentences = [
                f"Nothing is overdue. Customers owe you {self.money(owed.value)} in total, none of it past its due date."
            ]
        else:
            sentences = [
                f"Customers owe you {self.money(owed.value)}, of which {self.money(overdue.value)} is past its due date.",
                "Open the overdue list to remind them or mark payments received.",
            ]
        return ToolResult(facts, sentences, [], period)

    def cash(self, period: Period) -> ToolResult:
        r = self.report(period)
        facts = [
            _fact(r, k, period)
            for k in ("cash_in", "cash_out", "net_cash_movement", "cash_balance")
        ]
        balance = _m(r, "cash_balance")
        sentences = [
            f"In {period.label}, {self.money(_m(r, 'cash_in').value)} came in and {self.money(_m(r, 'cash_out').value)} went out (net {self.money(_m(r, 'net_cash_movement').value)}).",
            f"Your cash balance at the end of it is {self.money(balance.value)}."
            if balance.value is not None
            else "Add your opening cash balance in Settings to see your cash balance.",
            "Cash is not profit: it follows payment dates.",
        ]
        return ToolResult(facts, sentences, _limitations(r)[:1], period)

    def top_items(self, period: Period) -> ToolResult:
        r = self.report(period)
        rows = r.products if self.business.business_type.value == "product" else r.projects
        noun = "product" if self.business.business_type.value == "product" else "project"
        scored = [(row, next(m for m in row.metrics if m.key == "item_profit")) for row in rows]
        scored = [
            (row, m)
            for row, m in scored
            if m.value is not None
            and any(x.key == "item_net_revenue" and x.value for x in row.metrics)
        ]
        if not scored:
            return ToolResult(
                [], [f"There are no {noun}s with sales in {period.label} yet."], [], period
            )
        scored.sort(key=lambda pair: pair[1].value or Decimal(0), reverse=True)
        key = "productId" if noun == "product" else "projectId"
        filters = {key: "", "dateFrom": period.start.isoformat(), "dateTo": period.end.isoformat()}
        facts = [
            Fact(
                f"Profit of {row.name}",
                m.value,
                "money",
                period.label,
                {**filters, key: str(row.id)},
            )
            for row, m in scored[:5]
        ]
        best, worst = scored[0], scored[-1]
        sentences = [
            f"Your most profitable {noun} in {period.label} was {best[0].name} ({self.money(best[1].value)} after its share of overhead)."
        ]
        if len(scored) > 1:
            sentences.append(
                f"The least profitable was {worst[0].name} ({self.money(worst[1].value)})."
            )
        return ToolResult(facts, sentences, _limitations(r), period)


def _span(period: Period) -> str:
    return f"{period.start:%d %b %Y} to {period.end:%d %b %Y}"
