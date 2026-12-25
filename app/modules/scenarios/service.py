# ruff: noqa: E501
"""What-if scenarios: the same engine, run on a modified in-memory copy of the period's inputs.
Nothing here writes a transaction; the actual records are only read."""

import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated

from pydantic import Field
from sqlalchemy.orm import Session

from app.engine import Report, calculate
from app.engine.calculate import behaviour
from app.engine.models import Behaviour, EngineInput, Kind, Line, Payment, Role
from app.modules.businesses.models import Business
from app.modules.metrics import service as metrics
from app.shared.schemas import ApiSchema, RequestSchema

Percent = Annotated[Decimal, Field(ge=-100, le=1000, decimal_places=2)]
Monthly = Annotated[Decimal, Field(ge=0, le=10**12, decimal_places=3)]
NOT_COSTS = {
    Role.TAX_PAYMENT,
    Role.LOAN_REPAYMENT,
    Role.EQUIPMENT,
    Role.OWNER_DRAWINGS,
    Role.INTEREST,
    Role.INCOME_TAX,
    Role.REFUND,
    Role.DISCOUNT,
}


class Assumptions(RequestSchema):
    """Changes to the actual period. Percentages change the period's own lines; monthly amounts
    are added once per calendar month in the period."""

    price_change_pct: Percent = Decimal(0)
    volume_change_pct: Percent = Decimal(0)
    unit_cost_change_pct: Percent = Decimal(0)
    discount_pct: Annotated[Decimal, Field(ge=0, le=100, decimal_places=2)] = Decimal(0)
    service_rate_change_pct: Percent = Decimal(0)
    extra_ad_spend: Monthly = Decimal(0)
    extra_staff_cost: Monthly = Decimal(0)
    overhead_change_pct: Percent = Decimal(0)
    extra_overhead: Monthly = Decimal(0)


def _pct(value: Decimal) -> str:
    return f"{'+' if value > 0 else ''}{value.normalize():f}%"


def describe(a: Assumptions, currency: str, months: int) -> list[str]:
    """The assumptions in words, shown with every result."""
    out = []
    if a.price_change_pct:
        out.append(f"Selling prices {_pct(a.price_change_pct)} (same number of sales)")
    if a.volume_change_pct:
        out.append(
            f"Sales volume {_pct(a.volume_change_pct)} (revenue and cost of sales move with it)"
        )
    if a.unit_cost_change_pct:
        out.append(f"Unit costs (cost of sales) {_pct(a.unit_cost_change_pct)}")
    if a.discount_pct:
        out.append(f"A discount of {a.discount_pct.normalize():f}% on all sales")
    if a.service_rate_change_pct:
        out.append(f"Service rates {_pct(a.service_rate_change_pct)} on sales linked to a service")
    for label, amount in (
        ("Extra ad spend", a.extra_ad_spend),
        ("Extra staff cost", a.extra_staff_cost),
        ("Extra overhead", a.extra_overhead),
    ):
        if amount:
            out.append(
                f"{label} of {currency} {amount:,.2f} a month ({months} month{'s' if months > 1 else ''})"
            )
    if a.overhead_change_pct:
        out.append(f"Fixed running costs (overhead) {_pct(a.overhead_change_pct)}")
    return out or ["No changes: the scenario equals the actual figures"]


def months_in(start: date, end: date) -> int:
    return (end.year - start.year) * 12 + end.month - start.month + 1


def apply(data: EngineInput, a: Assumptions) -> EngineInput:
    """A modified copy of `data`; `data` itself is never changed (models are frozen)."""
    one = Decimal(1)
    price, volume = one + a.price_change_pct / 100, one + a.volume_change_pct / 100
    unit_cost, rate = one + a.unit_cost_change_pct / 100, one + a.service_rate_change_pct / 100
    overhead = one + a.overhead_change_pct / 100
    lines: list[Line] = []
    sales_total = Decimal(0)
    for line in data.lines:
        if not data.date_from <= line.occurred_on <= data.date_to:
            lines.append(line)
            continue
        factor = None
        if line.kind is Kind.INCOME and line.role is None:
            factor = price * volume * (rate if line.service_id else one)
        elif line.kind is Kind.COST_OF_SALES and line.role is None:
            factor = unit_cost * volume
        elif (
            line.kind is Kind.EXPENSE
            and line.role not in NOT_COSTS
            and behaviour(line) is Behaviour.FIXED
        ):
            factor = overhead
        if factor is None or factor == one:
            lines.append(line)
        else:
            lines.append(
                line.model_copy(
                    update={
                        "amount": max(line.amount * factor, Decimal(0)),
                        "amount_paid": None
                        if line.amount_paid is None
                        else line.amount_paid * factor,
                        "quantity": None
                        if line.quantity is None or line.kind is not Kind.INCOME
                        else line.quantity * volume,
                    }
                )
            )
        if line.kind is Kind.INCOME and line.role is None:
            sales_total += lines[-1].amount
    months = months_in(data.date_from, data.date_to)

    def added(label: str, amount: Decimal, role: Role | None) -> Line:
        return Line(
            id=uuid.uuid4(),
            kind=Kind.EXPENSE,
            category=f"Scenario: {label}",
            role=role,
            amount=amount,
            currency=data.currency,
            occurred_on=data.date_to,
            payment=Payment.PAID,
        )

    if a.discount_pct:
        lines.append(added("discount", sales_total * a.discount_pct / 100, Role.DISCOUNT))
    for label, amount, role in (
        ("extra ad spend", a.extra_ad_spend, Role.MARKETING),
        ("extra staff cost", a.extra_staff_cost, Role.SALARIES),
        ("extra overhead", a.extra_overhead, None),
    ):
        if amount:
            lines.append(added(label, amount * months, role))
    return data.model_copy(update={"lines": lines})


COMPARED = (
    "net_revenue",
    "cogs",
    "gross_profit",
    "gross_margin",
    "operating_expenses",
    "net_profit",
    "net_margin",
    "break_even_revenue",
    "net_cash_movement",
)


class Row(ApiSchema):
    key: str
    label: str
    unit: str
    actual: Decimal | None
    scenario: Decimal | None
    difference: Decimal | None


class ScenarioResult(ApiSchema):
    date_from: date
    date_to: date
    currency: str
    assumptions: list[str]  # always shown with the result
    rows: list[Row]
    calc_version: str


def run(
    session: Session, business: Business, date_from: date, date_to: date, a: Assumptions
) -> ScenarioResult:
    data = metrics.build_input(session, business, date_from, date_to)
    actual: Report = calculate(data)
    modelled: Report = calculate(apply(data, a))
    by_key = {m.key: m for m in actual.metrics}
    mod = {m.key: m for m in modelled.metrics}
    rows = []
    for key in COMPARED:
        x, y = by_key[key], mod[key]
        diff = None if x.value is None or y.value is None else y.value - x.value
        rows.append(
            Row(
                key=key,
                label=x.label,
                unit=x.unit.value,
                actual=x.value,
                scenario=y.value,
                difference=diff,
            )
        )
    return ScenarioResult(
        date_from=date_from,
        date_to=date_to,
        currency=data.currency,
        assumptions=describe(a, data.currency, months_in(date_from, date_to)),
        rows=rows,
        calc_version=actual.calc_version,
    )
