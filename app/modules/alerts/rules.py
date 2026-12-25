# ruff: noqa: E501, RUF001
"""Release A alert rules. Each rule reads engine figures (or plain sums of records), fires only
when the data supports it, and always returns its metric, comparison period, evidence (with the
filters that list the records) and a next step."""

import calendar
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.engine import Report
from app.engine.calculate import trend_report
from app.engine.trends import Granularity
from app.modules.businesses.models import Business
from app.modules.categories.models import Category, CategoryKind, CategoryRole
from app.modules.metrics import service as metrics
from app.modules.transactions.models import PaymentStatus, Transaction, TransactionStatus
from app.shared.money import format_amount


@dataclass(frozen=True, slots=True)
class RuleSpec:
    key: str
    title: str
    description: str  # shown with the threshold so the rule is never a black box
    unit: str  # "days" | "percent" | "months"
    default: Decimal
    minimum: Decimal
    maximum: Decimal


RULES: dict[str, RuleSpec] = {
    spec.key: spec
    for spec in (
        RuleSpec(
            "overdue_invoice",
            "Overdue invoices",
            "Customers owe you on invoices this many days past their due date.",
            "days",
            Decimal(1),
            Decimal(1),
            Decimal(365),
        ),
        RuleSpec(
            "low_margin",
            "Low margin",
            "Last month's margin (gross margin, or operating margin without cost of sales) fell below this percentage.",
            "percent",
            Decimal(20),
            Decimal(0),
            Decimal(100),
        ),
        RuleSpec(
            "expense_up",
            "Expense category up",
            "A cost category cost this much more last month than its average over the 3 months before.",
            "percent",
            Decimal(30),
            Decimal(5),
            Decimal(1000),
        ),
        RuleSpec(
            "negative_cash",
            "Cash going out faster than coming in",
            "More cash went out than came in for this many full months in a row.",
            "months",
            Decimal(2),
            Decimal(1),
            Decimal(12),
        ),
    )
}
# Not costs, or below operating profit: never "an expense category going up".
_SKIP_ROLES = {
    CategoryRole.TAX_PAYMENT,
    CategoryRole.LOAN_REPAYMENT,
    CategoryRole.EQUIPMENT,
    CategoryRole.OWNER_DRAWINGS,
    CategoryRole.INCOME_TAX,
    CategoryRole.REFUND,
    CategoryRole.DISCOUNT,
}


@dataclass(slots=True)
class Finding:
    rule_key: str
    fingerprint: str
    severity: str
    title: str
    metric: str
    comparison: str
    compared_from: date
    compared_to: date
    evidence: list[dict[str, Any]]
    next_step: str
    next_step_link: str

    def __post_init__(self) -> None:
        # The acceptance rule: no alert without comparison, evidence and next step.
        if not (self.comparison and self.evidence and self.next_step and self.next_step_link):
            raise ValueError(
                f"alert {self.fingerprint} is missing its comparison, evidence or next step"
            )
        if not all(item.get("filters") for item in self.evidence):
            raise ValueError(f"alert {self.fingerprint} has evidence without records")


@dataclass(slots=True)
class Context:
    session: Session
    business: Business
    today: date
    currency: str
    thresholds: dict[str, Decimal]
    held_back: list[str] = field(default_factory=list)  # rules skipped because of the data

    def money(self, value: Decimal) -> str:
        return f"{self.currency} {format_amount(value, self.currency)}"


def month_range(day: date, back: int = 0) -> tuple[date, date]:
    """The calendar month `back` months before the month of `day`."""
    year, month = day.year, day.month - back
    while month <= 0:
        year, month = year - 1, month + 12
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def _period(start: date, end: date) -> dict[str, str]:
    return {"dateFrom": start.isoformat(), "dateTo": end.isoformat(), "status": "posted"}


def _metric(report: Report, key: str) -> Any:
    return next(m for m in report.metrics if m.key == key)


def overdue_invoices(c: Context) -> list[Finding]:
    days = int(c.thresholds["overdue_invoice"])
    cutoff = c.today - timedelta(days=days)
    rows = (
        c.session.execute(
            select(Transaction)
            .join(Category, Category.id == Transaction.category_id)
            .where(
                Transaction.business_id == c.business.id,
                Transaction.archived_at.is_(None),
                Transaction.status == TransactionStatus.POSTED,
                Transaction.kind == CategoryKind.INCOME,
                Transaction.payment_status != PaymentStatus.PAID,
                Transaction.due_on.is_not(None),
                Transaction.due_on <= cutoff,
            )
            .order_by(Transaction.due_on)
        )
        .scalars()
        .all()
    )
    if not rows:
        return []
    owed = [t.amount - (t.amount_paid or 0) for t in rows]
    total = sum(owed, Decimal(0))
    oldest = rows[0].due_on or c.today
    evidence = [
        {
            "label": f"{t.counterparty or t.description or 'Invoice'}, due {t.due_on}",
            "value": format_amount(o, c.currency),
            "filters": {"tx": str(t.id)},
        }
        for t, o in list(zip(rows, owed, strict=True))[:5]
    ]
    evidence.append(
        {
            "label": "All overdue invoices",
            "value": format_amount(total, c.currency),
            "filters": {"payment": "overdue", "kind": "income", "status": "posted"},
        }
    )
    late = (c.today - oldest).days
    return [
        Finding(
            rule_key="overdue_invoice",
            fingerprint="overdue_invoice",
            severity="critical" if late > 30 else "warning",
            title=f"{len(rows)} invoice{'s' if len(rows) > 1 else ''} overdue",
            metric=f"{c.money(total)} still owed, oldest {late} days late",
            comparison=f"Due dates up to {cutoff} compared with today ({c.today})",
            compared_from=oldest,
            compared_to=c.today,
            evidence=evidence,
            next_step="Remind these customers, or mark the invoices paid if the money arrived.",
            next_step_link="/transactions?payment=overdue&period=all",
        )
    ]


def low_margin(c: Context, last: Report, before: Report) -> list[Finding]:
    threshold = c.thresholds["low_margin"]
    revenue = _metric(last, "net_revenue")
    if not revenue.value or revenue.value <= 0 or not _metric(before, "net_revenue").value:
        c.held_back.append("low_margin: needs revenue last month and the month before")
        return []
    if not _quality_ok(last):
        c.held_back.append(
            "low_margin: uncategorised costs or possible duplicates make the margin unreliable"
        )
        return []
    key = "gross_margin" if (_metric(last, "cogs").value or 0) > 0 else "operating_margin"
    margin, previous = _metric(last, key), _metric(before, key)
    if margin.value is None or margin.value >= threshold:
        return []
    start, end = last.date_from, last.date_to
    costs = _metric(last, "cogs" if key == "gross_margin" else "operating_expenses")
    evidence = [
        {"label": "Revenue last month", "value": str(revenue.value), "filters": revenue.drilldown},
        {"label": costs.label, "value": str(costs.value), "filters": costs.drilldown},
    ]
    evidence = [e for e in evidence if e["filters"]]
    prev = "n/a" if previous.value is None else f"{previous.value}%"
    return (
        [
            Finding(
                rule_key="low_margin",
                fingerprint=f"low_margin:{start:%Y-%m}",
                severity="critical" if margin.value < 0 else "warning",
                title=f"{margin.label} below {threshold.normalize():f}%",
                metric=f"{margin.label} {margin.value}% in {start:%B %Y}",
                comparison=f"{start:%B %Y} ({margin.value}%) vs {before.date_from:%B %Y} ({prev}); your threshold is {threshold.normalize():f}%",
                compared_from=before.date_from,
                compared_to=end,
                evidence=evidence,
                next_step="Check prices and the biggest costs: open the products or the profit breakdown.",
                next_step_link="/products"
                if c.business.business_type.value == "product"
                else "/breakdown",
            )
        ]
        if evidence
        else []
    )


def expense_up(c: Context, last: Report) -> list[Finding]:
    threshold = c.thresholds["expense_up"]
    last_from, last_to = last.date_from, last.date_to
    hist_from, _ = month_range(last_from, 3)
    if not _quality_ok(last, uncategorised=False):
        c.held_back.append("expense_up: possible duplicates would distort the comparison")
        return []
    month = func.date_trunc("month", Transaction.occurred_on)
    rows = c.session.execute(
        select(Category.id, Category.name, month, func.sum(Transaction.amount))
        .join(Category, Category.id == Transaction.category_id)
        .where(
            Transaction.business_id == c.business.id,
            Transaction.archived_at.is_(None),
            Transaction.status == TransactionStatus.POSTED,
            Transaction.kind != CategoryKind.INCOME,
            Transaction.occurred_on.between(hist_from, last_to),
            (Category.role.is_(None)) | (Category.role.not_in(_SKIP_ROLES)),
        )
        .group_by(Category.id, Category.name, month)
    ).all()
    by_category: dict[uuid.UUID, dict[date, Decimal]] = defaultdict(dict)
    names: dict[uuid.UUID, str] = {}
    for category_id, name, start, total in rows:
        by_category[category_id][start.date() if hasattr(start, "date") else start] = total
        names[category_id] = name
    findings = []
    for category_id, months in by_category.items():
        current = months.get(last_from, Decimal(0))
        history = [v for k, v in months.items() if k < last_from]
        if len(history) < 2 or current <= 0:  # minimum history: two of the three months before
            continue
        average = sum(history, Decimal(0)) / 3
        if average <= 0 or current <= average * (1 + threshold / 100):
            continue
        rise = (current - average) / average * 100
        findings.append(
            Finding(
                rule_key="expense_up",
                fingerprint=f"expense_up:{category_id}:{last_from:%Y-%m}",
                severity="warning",
                title=f"{names[category_id]} up {rise:.0f}%",
                metric=f"{c.money(current)} on {names[category_id]} in {last_from:%B %Y}",
                comparison=f"{last_from:%B %Y} vs the average of {hist_from:%B}–{(last_from - timedelta(days=1)):%B %Y} ({c.money(average)} a month); your threshold is {threshold.normalize():f}%",
                compared_from=hist_from,
                compared_to=last_to,
                evidence=[
                    {
                        "label": f"{names[category_id]}, {last_from:%B %Y}",
                        "value": format_amount(current, c.currency),
                        "filters": {**_period(last_from, last_to), "categoryId": str(category_id)},
                    },
                    {
                        "label": f"{names[category_id]}, the 3 months before",
                        "value": format_amount(sum(history, Decimal(0)), c.currency),
                        "filters": {
                            **_period(hist_from, last_from - timedelta(days=1)),
                            "categoryId": str(category_id),
                        },
                    },
                ],
                next_step=f"Look through last month's {names[category_id]} entries for one-off or duplicated costs.",
                next_step_link=f"/transactions?category={category_id}&period=custom&from={last_from}&to={last_to}",
            )
        )
    return findings


def negative_cash(c: Context) -> list[Finding]:
    months = int(c.thresholds["negative_cash"])
    first, _ = month_range(c.today, months)
    _, last = month_range(c.today, 1)
    data = metrics.build_input(c.session, c.business, first, last)
    buckets = trend_report(data, Granularity.MONTH)
    if len(buckets) < months or any(
        b.values["cash_in"] == 0 and b.values["cash_out"] == 0 for b in buckets
    ):
        c.held_back.append("negative_cash: needs cash movement in each of the months")
        return []
    if any(b.values["net_cash_movement"] >= 0 for b in buckets):
        return []
    total = sum((b.values["net_cash_movement"] for b in buckets), Decimal(0))
    return [
        Finding(
            rule_key="negative_cash",
            fingerprint=f"negative_cash:{first:%Y-%m}:{last:%Y-%m}",
            severity="critical" if months >= 3 else "warning",
            title=f"Cash out more than cash in for {months} month{'s' if months > 1 else ''}",
            metric=f"Net cash {c.money(total)} over {first:%B}–{last:%B %Y}",
            comparison=f"Cash in vs cash out, month by month, {first:%B} to {last:%B %Y}",
            compared_from=first,
            compared_to=last,
            evidence=[
                {
                    "label": f"{b.label}: in {b.values['cash_in']}, out {b.values['cash_out']}",
                    "value": str(b.values["net_cash_movement"]),
                    "filters": {
                        "paidFrom": b.date_from.isoformat(),
                        "paidTo": b.date_to.isoformat(),
                        "status": "posted",
                    },
                }
                for b in buckets
            ],
            next_step="See where the cash went and chase what customers owe; check the cash figures on the dashboard.",
            next_step_link="/breakdown",
        )
    ]


def _quality_ok(report: Report, *, uncategorised: bool = True) -> bool:
    checks = {c.key: c.passed for c in report.data_quality.checks}
    return checks.get("duplicates", True) and (
        not uncategorised or checks.get("uncategorised", True)
    )


def evaluate(c: Context, enabled: set[str]) -> list[Finding]:
    last_from, last_to = month_range(c.today, 1)
    before_from, before_to = month_range(c.today, 2)
    findings: list[Finding] = []
    if "overdue_invoice" in enabled:
        findings += overdue_invoices(c)
    if {"low_margin", "expense_up"} & enabled:
        last = metrics.report(c.session, c.business, last_from, last_to)
        if "low_margin" in enabled:
            findings += low_margin(
                c, last, metrics.report(c.session, c.business, before_from, before_to)
            )
        if "expense_up" in enabled:
            findings += expense_up(c, last)
    if "negative_cash" in enabled:
        findings += negative_cash(c)
    return findings
