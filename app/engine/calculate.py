# ruff: noqa: E501, RUF002
"""Computes every Release A metric from an EngineInput. Pure: no I/O, no clock, no randomness."""

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import TYPE_CHECKING, Any

from app.engine.definitions import SPECS
from app.engine.models import (
    Basis,
    Behaviour,
    Check,
    DataQuality,
    Dimension,
    EngineInput,
    Figure,
    Kind,
    Line,
    MetricResult,
    Mode,
    Payment,
    Report,
    Role,
    Source,
    Unit,
)
from app.engine.version import CALC_VERSION

if TYPE_CHECKING:
    from app.engine.trends import Bucket, Granularity

ZERO = Decimal(0)
HUNDRED = Decimal(100)
CONTRA = {Role.REFUND, Role.DISCOUNT}
NOT_A_COST = {Role.TAX_PAYMENT, Role.LOAN_REPAYMENT, Role.EQUIPMENT, Role.OWNER_DRAWINGS}
BELOW_OPERATING = {Role.INTEREST, Role.INCOME_TAX}
NON_CASH = {Role.DISCOUNT, Role.DEPRECIATION}  # never move cash, never owed
VARIABLE_ROLES = {Role.PAYMENT_FEE, Role.SHIPPING, Role.PACKAGING}
NOT_A_COST_REASON = {
    Role.TAX_PAYMENT: "Tax paid to the government settles tax you collected; not a cost",
    Role.LOAN_REPAYMENT: "Repaying a loan is not a cost (interest is)",
    Role.EQUIPMENT: "Equipment is an asset, not a cost of this period (depreciation is)",
    Role.OWNER_DRAWINGS: "Money the owner takes out is not a business cost",
}
UNCATEGORISED_LIMIT = Decimal(10)  # percent
DUPLICATE_BANNER = Decimal(5)  # percent
CASH_CHECK_DAYS = 31
CASH_TOLERANCE = Decimal("0.01")  # 1% of the checked balance
_STEP = {
    Unit.PERCENT: Decimal("0.1"),
    Unit.RATIO: Decimal("0.01"),
    Unit.QUANTITY: Decimal("0.001"),
    Unit.COUNT: Decimal(1),
    Unit.DAYS: Decimal(1),
}


def div(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    """a ÷ b, or None when either is missing or b is 0 (never 0 or infinity)."""
    if a is None or b is None or b == 0:
        return None
    return a / b


def pct(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    value = div(a, b)
    return None if value is None else value * HUNDRED


@dataclass(slots=True)
class Entry:
    """A line converted to the base currency, with its tax split out."""

    line: Line
    gross: Decimal  # base currency, tax included
    tax: Decimal
    paid: Decimal  # base currency, the part already paid

    @property
    def net(self) -> Decimal:
        return self.gross - self.tax

    @property
    def outstanding(self) -> Decimal:
        return self.gross - self.paid


def _is_sale(line: Line) -> bool:
    return line.kind is Kind.INCOME and line.role is None


def _is_contra(line: Line) -> bool:
    return line.role in CONTRA


def _is_cost(line: Line) -> bool:
    return line.kind is not Kind.INCOME and line.role not in CONTRA


def _is_operating_cost(line: Line) -> bool:
    return _is_cost(line) and line.role not in NOT_A_COST and line.role not in BELOW_OPERATING


def behaviour(line: Line) -> Behaviour:
    if line.behaviour is not None:
        return line.behaviour
    if line.kind is Kind.COST_OF_SALES or line.role in VARIABLE_ROLES:
        return Behaviour.VARIABLE
    return Behaviour.FIXED


def _cash_date(line: Line) -> date:
    return line.paid_on or line.occurred_on


def _by_category(
    entries: Iterable[Entry], value: Callable[[Entry], Decimal]
) -> list[tuple[str, Decimal]]:
    totals: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for entry in entries:
        totals[entry.line.category] += value(entry)
    return sorted(totals.items(), key=lambda item: (-abs(item[1]), item[0]))


@dataclass(slots=True)
class Ctx:
    data: EngineInput
    basis: Basis
    entries: list[Entry] = field(default_factory=list)  # all usable lines
    period: list[Entry] = field(default_factory=list)  # usable lines dated in the period
    missing_fx: list[Line] = field(default_factory=list)
    common: list[str] = field(default_factory=list)  # warnings shown on every money figure

    def round(self, value: Decimal | None, unit: Unit) -> Decimal | None:
        if value is None:
            return None
        step = (
            Decimal(1).scaleb(-self.data.currency_decimals) if unit is Unit.MONEY else _STEP[unit]
        )
        result = value.quantize(step, rounding=ROUND_HALF_UP)
        return abs(result) if result == 0 else result  # never "-0"

    def figure(
        self,
        label: str,
        value: Decimal | None,
        unit: Unit = Unit.MONEY,
        note: str | None = None,
        *,
        source: Source = Source.CALCULATED,
        filters: dict[str, str] | None = None,
    ) -> Figure:
        return Figure(
            label=label,
            value=self.round(value, unit),
            unit=unit,
            note=note,
            source=source,
            filters=filters or {},
        )

    def records(
        self, label: str, value: Decimal, filters: dict[str, str], note: str | None = None
    ) -> Figure:
        """A total of transactions in the period; `filters` list exactly those records."""
        period = {
            "dateFrom": self.data.date_from.isoformat(),
            "dateTo": self.data.date_to.isoformat(),
        }
        return self.figure(
            label, value, note=note, source=Source.RECORDS, filters={**period, **filters}
        )

    def categories(
        self, pairs: list[tuple[str, Decimal]], note: str | None = None, sign: int = 1
    ) -> list[Figure]:
        return [self.figure(name, amount * sign, note=note) for name, amount in pairs]

    def result(
        self,
        key: str,
        value: Decimal | None,
        *,
        basis: Basis | None = None,
        inputs: list[Figure] | None = None,
        included: list[Figure] | None = None,
        excluded: list[Figure] | None = None,
        warnings: list[str] | None = None,
        reason: str | None = None,
        estimate: bool = False,
    ) -> MetricResult:
        spec = SPECS[key]
        notes = list(warnings or [])
        if spec.unit is Unit.MONEY:
            notes = [*self.common, *notes]
        return MetricResult(
            key=key,
            label=spec.label,
            family=spec.family,
            definition=spec.definition,
            formula_id=spec.formula_id,
            formula=spec.formula,
            value=self.round(value, spec.unit),
            unit=spec.unit,
            basis=basis or self.basis,
            estimate=estimate and value is not None,
            unavailable_reason=None if value is not None else (reason or "Not enough data yet."),
            inputs=inputs or [],
            included=included or [],
            excluded=excluded or [],
            warnings=list(dict.fromkeys(notes)),
            calc_version=CALC_VERSION,
        )


def _prepare(data: EngineInput) -> Ctx:
    ctx = Ctx(data, Basis.SALES_DATE if data.mode is Mode.PRODUCT else Basis.INVOICED)
    for line in data.lines:
        if line.currency == data.currency:
            rate = Decimal(1)
        elif line.fx_rate is not None:
            rate = line.fx_rate
        else:
            ctx.missing_fx.append(line)
            continue
        gross = line.amount * rate
        tax = gross * line.tax_rate / (HUNDRED + line.tax_rate) if line.tax_rate else ZERO
        if line.payment is Payment.PAID:
            paid = gross
        elif line.payment is Payment.PARTIAL:
            paid = (line.amount_paid or ZERO) * rate
        else:
            paid = ZERO
        entry = Entry(line, gross, tax, paid)
        ctx.entries.append(entry)
        if data.date_from <= line.occurred_on <= data.date_to:
            ctx.period.append(entry)
    if ctx.missing_fx:
        currencies = ", ".join(sorted({line.currency for line in ctx.missing_fx}))
        ctx.common.append(
            f"{len(ctx.missing_fx)} transaction(s) in {currencies} have no exchange rate and are left out."
        )
    return ctx


@dataclass(slots=True)
class Totals:
    gross_sales: Decimal
    discounts: Decimal
    refunds: Decimal
    net_revenue: Decimal
    cogs: Decimal
    opex: Decimal
    variable: Decimal
    fixed: Decimal
    depreciation: Decimal
    interest: Decimal
    other_income: Decimal
    income_tax: Decimal
    units: Decimal
    units_missing: int


def _sum(entries: Iterable[Entry], value: Callable[[Entry], Decimal] = lambda e: e.net) -> Decimal:
    return sum((value(e) for e in entries), ZERO)


def _units(entries: Iterable[Entry]) -> tuple[Decimal, int]:
    """Quantities on the given sales, and how many of them have no quantity."""
    total, missing = ZERO, 0
    for entry in entries:
        if entry.line.quantity is None:
            missing += 1
        else:
            total += entry.line.quantity
    return total, missing


def _totals(period: list[Entry]) -> Totals:
    sales = [e for e in period if _is_sale(e.line)]
    operating = [e for e in period if _is_operating_cost(e.line)]

    def role(r: Role) -> Decimal:
        return _sum(e for e in period if e.line.role is r and _is_cost(e.line))

    discounts = _sum(e for e in period if e.line.role is Role.DISCOUNT)
    refunds = _sum(e for e in period if e.line.role is Role.REFUND)
    gross = _sum(sales)
    units, missing = _units(sales)
    return Totals(
        gross_sales=gross,
        discounts=discounts,
        refunds=refunds,
        net_revenue=gross - discounts - refunds,
        cogs=_sum(e for e in operating if e.line.kind is Kind.COST_OF_SALES),
        opex=_sum(e for e in operating if e.line.kind is Kind.EXPENSE),
        variable=_sum(e for e in operating if behaviour(e.line) is Behaviour.VARIABLE),
        fixed=_sum(e for e in operating if behaviour(e.line) is Behaviour.FIXED),
        depreciation=role(Role.DEPRECIATION),
        interest=role(Role.INTEREST),
        other_income=_sum(
            e for e in period if e.line.kind is Kind.INCOME and e.line.role is Role.OTHER_INCOME
        ),
        income_tax=role(Role.INCOME_TAX),
        units=units,
        units_missing=missing,
    )


def _units_warning(t: Totals) -> list[str]:
    if t.units_missing:
        return [f"{t.units_missing} sale(s) have no quantity, so per-unit figures may be off."]
    return []


def _excluded_costs(ctx: Ctx, entries: list[Entry]) -> list[Figure]:
    """Costs in the period that a profit figure leaves out, with the reason."""
    figures: list[Figure] = []
    for role in sorted(NOT_A_COST | BELOW_OPERATING, key=lambda r: r.value):
        picked = [e for e in entries if _is_cost(e.line) and e.line.role is role]
        if not picked:
            continue
        reason = NOT_A_COST_REASON.get(role) or (
            "Interest is below operating profit"
            if role is Role.INTEREST
            else "Income tax is below profit before tax"
        )
        figures += ctx.categories(_by_category(picked, lambda e: e.net), note=reason)
    tax = _sum((e for e in entries if _is_cost(e.line)), lambda e: e.tax)
    if tax:
        figures.append(ctx.figure("Tax inside costs", tax, note="Goes to input tax, not a cost"))
    return figures


def _revenue_metrics(ctx: Ctx, t: Totals) -> list[MetricResult]:
    period = ctx.period
    sales = [e for e in period if _is_sale(e.line)]
    contra = [e for e in period if _is_contra(e.line)]
    other = [e for e in period if e.line.kind is Kind.INCOME and e.line.role is Role.OTHER_INCOME]
    sales_tax = _sum(sales, lambda e: e.tax)
    rev_excluded = [
        *ctx.categories(_by_category(other, lambda e: e.net), note="Other income is not revenue"),
        *(
            [ctx.figure("Sales tax inside sales", sales_tax, note="Goes to sales tax collected")]
            if sales_tax
            else []
        ),
    ]
    fees = _sum(e for e in period if e.line.role is Role.PAYMENT_FEE and _is_cost(e.line))
    if fees:
        rev_excluded.append(ctx.figure("Payment fees", fees, note="A cost, deducted once in costs"))
    returned, _ = _units(e for e in period if e.line.role is Role.REFUND)
    orders = Decimal(len(sales))
    unit_warn = _units_warning(t)
    net_inputs = [
        ctx.figure("Gross sales", t.gross_sales),
        ctx.figure("Discounts", t.discounts),
        ctx.figure("Refunds", t.refunds),
    ]
    return [
        ctx.result(
            "gross_sales",
            t.gross_sales,
            included=ctx.categories(_by_category(sales, lambda e: e.net)),
            excluded=rev_excluded,
        ),
        ctx.result(
            "discounts",
            t.discounts,
            included=ctx.categories(
                _by_category([e for e in contra if e.line.role is Role.DISCOUNT], lambda e: e.net)
            ),
        ),
        ctx.result(
            "refunds",
            t.refunds,
            included=ctx.categories(
                _by_category([e for e in contra if e.line.role is Role.REFUND], lambda e: e.net)
            ),
        ),
        ctx.result(
            "net_revenue",
            t.net_revenue,
            inputs=net_inputs,
            included=[
                *ctx.categories(_by_category(sales, lambda e: e.net)),
                *ctx.categories(_by_category(contra, lambda e: e.net), sign=-1),
            ],
            excluded=rev_excluded,
            warnings=["Revenue is negative: refunds and discounts are more than sales."]
            if t.net_revenue < 0
            else [],
        ),
        ctx.result("orders", orders),
        ctx.result(
            "aov",
            div(t.net_revenue, orders),
            inputs=[
                ctx.figure("Net revenue", t.net_revenue),
                ctx.figure("Orders", orders, Unit.COUNT),
            ],
            reason="No sales in this period.",
        ),
        ctx.result("units_sold", t.units, warnings=unit_warn),
        ctx.result(
            "revenue_per_unit",
            div(t.net_revenue, t.units),
            inputs=[
                ctx.figure("Net revenue", t.net_revenue),
                ctx.figure("Units sold", t.units, Unit.QUANTITY),
            ],
            warnings=unit_warn,
            reason="No quantities on sales in this period.",
        ),
        ctx.result(
            "refund_rate",
            pct(t.refunds, t.gross_sales),
            inputs=[ctx.figure("Refunds", t.refunds), ctx.figure("Gross sales", t.gross_sales)],
            reason="No sales in this period.",
        ),
        ctx.result(
            "return_rate",
            pct(returned, t.units),
            inputs=[
                ctx.figure("Returned units", returned, Unit.QUANTITY),
                ctx.figure("Units sold", t.units, Unit.QUANTITY),
            ],
            warnings=unit_warn,
            reason="No quantities on sales in this period.",
        ),
    ]


def _cost_and_profit_metrics(ctx: Ctx, t: Totals, quality_ok: bool) -> list[MetricResult]:
    period = ctx.period
    operating = [e for e in period if _is_operating_cost(e.line)]
    cogs_lines = [e for e in operating if e.line.kind is Kind.COST_OF_SALES]
    opex_lines = [e for e in operating if e.line.kind is Kind.EXPENSE]
    variable_lines = [e for e in operating if behaviour(e.line) is Behaviour.VARIABLE]
    fixed_lines = [e for e in operating if behaviour(e.line) is Behaviour.FIXED]
    excluded = _excluded_costs(ctx, period)
    rent = _sum(e for e in operating if e.line.role is Role.RENT)
    salaries = _sum(e for e in operating if e.line.role is Role.SALARIES)
    nr = t.net_revenue
    nr_fig = ctx.figure("Net revenue", nr)
    gross_profit = nr - t.cogs
    operating_profit = gross_profit - t.opex
    pbt = operating_profit - t.interest + t.other_income
    net_profit = pbt - t.income_tax
    contribution = nr - t.variable
    unit_warn = _units_warning(t)
    no_revenue = "No revenue in this period."
    estimate_note = (
        []
        if quality_ok
        else ["Estimate: your data hasn't passed all the checks yet (see data quality)."]
    )
    loss = ["This is a loss."] if net_profit < 0 else []

    def cat(lines: list[Entry]) -> list[Figure]:
        return ctx.categories(_by_category(lines, lambda e: e.net))

    return [
        ctx.result(
            "cogs",
            t.cogs,
            included=cat(cogs_lines),
            excluded=[f for f in excluded if f.note and "input tax" in f.note],
        ),
        ctx.result(
            "cogs_per_unit",
            div(t.cogs, t.units),
            inputs=[ctx.figure("COGS", t.cogs), ctx.figure("Units sold", t.units, Unit.QUANTITY)],
            warnings=unit_warn,
            reason="No quantities on sales in this period.",
        ),
        ctx.result("operating_expenses", t.opex, included=cat(opex_lines), excluded=excluded),
        ctx.result("variable_costs", t.variable, included=cat(variable_lines), excluded=excluded),
        ctx.result("fixed_costs", t.fixed, included=cat(fixed_lines), excluded=excluded),
        ctx.result("rent", rent, included=cat([e for e in operating if e.line.role is Role.RENT])),
        ctx.result(
            "salaries",
            salaries,
            included=cat([e for e in operating if e.line.role is Role.SALARIES]),
        ),
        ctx.result(
            "opex_ratio",
            pct(t.opex, nr) if nr > 0 else None,
            inputs=[ctx.figure("Operating expenses", t.opex), nr_fig],
            reason=no_revenue,
        ),
        ctx.result(
            "rent_pct_revenue",
            pct(rent, nr) if nr > 0 else None,
            inputs=[ctx.figure("Rent", rent), nr_fig],
            reason=no_revenue,
        ),
        ctx.result(
            "salary_pct_revenue",
            pct(salaries, nr) if nr > 0 else None,
            inputs=[ctx.figure("Salaries", salaries), nr_fig],
            reason=no_revenue,
        ),
        ctx.result(
            "gross_profit",
            gross_profit,
            inputs=[nr_fig, ctx.figure("COGS", t.cogs)],
            included=[nr_fig, *ctx.categories(_by_category(cogs_lines, lambda e: e.net), sign=-1)],
        ),
        ctx.result(
            "gross_margin",
            pct(gross_profit, nr) if nr > 0 else None,
            inputs=[ctx.figure("Gross profit", gross_profit), nr_fig],
            reason=no_revenue,
        ),
        ctx.result(
            "contribution",
            contribution,
            inputs=[nr_fig, ctx.figure("Variable costs", t.variable)],
            included=[
                nr_fig,
                *ctx.categories(_by_category(variable_lines, lambda e: e.net), sign=-1),
            ],
        ),
        ctx.result(
            "contribution_margin",
            pct(contribution, nr) if nr > 0 else None,
            inputs=[ctx.figure("Contribution", contribution), nr_fig],
            reason=no_revenue,
        ),
        ctx.result(
            "operating_profit",
            operating_profit,
            inputs=[
                ctx.figure("Gross profit", gross_profit),
                ctx.figure("Operating expenses", t.opex),
            ],
            included=[
                ctx.figure("Gross profit", gross_profit),
                *ctx.categories(_by_category(opex_lines, lambda e: e.net), sign=-1),
            ],
            excluded=excluded,
        ),
        ctx.result(
            "operating_margin",
            pct(operating_profit, nr) if nr > 0 else None,
            inputs=[ctx.figure("Operating profit", operating_profit), nr_fig],
            reason=no_revenue,
        ),
        ctx.result(
            "ebitda",
            operating_profit + t.depreciation,
            inputs=[
                ctx.figure("Operating profit", operating_profit),
                ctx.figure("Depreciation", t.depreciation),
            ],
        ),
        ctx.result(
            "other_income",
            t.other_income,
            included=cat(
                [
                    e
                    for e in period
                    if e.line.kind is Kind.INCOME and e.line.role is Role.OTHER_INCOME
                ]
            ),
        ),
        ctx.result(
            "profit_before_tax",
            pbt,
            inputs=[
                ctx.figure("Operating profit", operating_profit),
                ctx.figure("Interest", t.interest),
                ctx.figure("Other income", t.other_income),
            ],
        ),
        ctx.result(
            "income_tax",
            t.income_tax,
            included=cat(
                [e for e in period if _is_cost(e.line) and e.line.role is Role.INCOME_TAX]
            ),
        ),
        ctx.result(
            "net_profit",
            net_profit,
            inputs=[
                nr_fig,
                ctx.figure("COGS", t.cogs),
                ctx.figure("Operating expenses", t.opex),
                ctx.figure("Interest", t.interest),
                ctx.figure("Other income", t.other_income),
                ctx.figure("Income tax", t.income_tax),
            ],
            included=[nr_fig, *ctx.categories(_by_category(operating, lambda e: e.net), sign=-1)],
            excluded=excluded,
            warnings=[*estimate_note, *loss],
            estimate=not quality_ok,
        ),
        ctx.result(
            "net_margin",
            pct(net_profit, nr) if nr > 0 else None,
            inputs=[ctx.figure("Net profit", net_profit), nr_fig],
            warnings=estimate_note,
            reason=no_revenue,
            estimate=not quality_ok,
        ),
        ctx.result(
            "net_profit_per_unit",
            div(net_profit, t.units),
            inputs=[
                ctx.figure("Net profit", net_profit),
                ctx.figure("Units sold", t.units, Unit.QUANTITY),
            ],
            warnings=[*estimate_note, *unit_warn],
            reason="No quantities on sales in this period.",
            estimate=not quality_ok,
        ),
    ]


def _break_even_metrics(ctx: Ctx, t: Totals) -> list[MetricResult]:
    nr = t.net_revenue
    contribution = nr - t.variable
    ratio = div(contribution, nr) if nr > 0 else None
    per_unit = div(contribution, t.units)
    useful_ratio = ratio if ratio is not None and ratio > 0 else None
    useful_unit = per_unit if per_unit is not None and per_unit > 0 else None
    not_covering = "Variable costs are as high as revenue, so no amount of sales breaks even."
    be_revenue = div(t.fixed, useful_ratio)
    be_reason = "No revenue in this period." if nr <= 0 else not_covering
    fixed_fig = ctx.figure("Fixed costs", t.fixed)
    safety = None if be_revenue is None else nr - be_revenue
    return [
        ctx.result(
            "contribution_ratio",
            ratio,
            inputs=[ctx.figure("Contribution", contribution), ctx.figure("Net revenue", nr)],
            reason="No revenue in this period.",
        ),
        ctx.result(
            "break_even_revenue",
            be_revenue,
            inputs=[fixed_fig, ctx.figure("Contribution ratio", ratio, Unit.RATIO)],
            reason=be_reason,
        ),
        ctx.result(
            "break_even_units",
            div(t.fixed, useful_unit),
            inputs=[fixed_fig, ctx.figure("Contribution per unit", per_unit)],
            warnings=_units_warning(t),
            reason="No quantities on sales in this period." if t.units == 0 else not_covering,
        ),
        ctx.result(
            "margin_of_safety",
            safety,
            inputs=[ctx.figure("Net revenue", nr), ctx.figure("Break-even revenue", be_revenue)],
            reason=be_reason,
        ),
        ctx.result(
            "margin_of_safety_pct",
            pct(safety, nr) if nr > 0 else None,
            inputs=[ctx.figure("Margin of safety", safety), ctx.figure("Net revenue", nr)],
            reason=be_reason,
        ),
    ]


def _tax_metrics(ctx: Ctx, t: Totals, pbt: Decimal) -> list[MetricResult]:
    period = ctx.period
    collected_in = _sum((e for e in period if _is_sale(e.line)), lambda e: e.tax)
    returned = _sum((e for e in period if _is_contra(e.line)), lambda e: e.tax)
    collected = collected_in - returned
    costs = [e for e in period if _is_cost(e.line)]
    input_tax = _sum(costs, lambda e: e.tax)
    payments = _sum(e for e in costs if e.line.role is Role.TAX_PAYMENT)
    no_tax = (
        []
        if any(e.line.tax_rate for e in period)
        else ["No transactions in this period have a tax line."]
    )
    return [
        ctx.result(
            "sales_tax_collected",
            collected,
            inputs=[
                ctx.figure("Tax inside sales", collected_in),
                ctx.figure("Tax inside refunds and discounts", returned),
            ],
            warnings=no_tax,
        ),
        ctx.result(
            "input_tax",
            input_tax,
            included=ctx.categories(_by_category([e for e in costs if e.tax], lambda e: e.tax)),
            warnings=no_tax,
        ),
        ctx.result(
            "net_tax_payable",
            collected - input_tax,
            inputs=[
                ctx.figure("Sales tax collected", collected),
                ctx.figure("Input tax", input_tax),
            ],
            warnings=["Arithmetic on the tax rates you entered, not tax advice."],
        ),
        ctx.result(
            "tax_pct_revenue",
            pct(payments + t.income_tax, t.net_revenue) if t.net_revenue > 0 else None,
            inputs=[
                ctx.figure("Tax payments", payments),
                ctx.figure("Income tax", t.income_tax),
                ctx.figure("Net revenue", t.net_revenue),
            ],
            reason="No revenue in this period.",
        ),
        ctx.result(
            "effective_tax_rate",
            pct(t.income_tax, pbt) if pbt > 0 else None,
            inputs=[ctx.figure("Income tax", t.income_tax), ctx.figure("Profit before tax", pbt)],
            reason="No profit before tax in this period.",
        ),
    ]


def _cash_amount(entry: Entry) -> Decimal:
    """Signed cash amount of a line: + money in, − money out, 0 for unpaid and non-cash lines."""
    if entry.line.role in NON_CASH:
        return ZERO
    return (
        entry.paid if entry.line.kind is Kind.INCOME and not _is_contra(entry.line) else -entry.paid
    )


def cash_balance_at(ctx: Ctx, day: date) -> Decimal | None:
    data = ctx.data
    if data.opening_cash is None:
        return None
    start = data.opening_date or date.min
    return data.opening_cash + _sum(
        (e for e in ctx.entries if start <= _cash_date(e.line) <= day), _cash_amount
    )


def _cash_metrics(ctx: Ctx) -> list[MetricResult]:
    data = ctx.data
    moved = [
        e
        for e in ctx.entries
        if data.date_from <= _cash_date(e.line) <= data.date_to and _cash_amount(e)
    ]
    cash_in = [e for e in moved if _cash_amount(e) > 0]
    cash_out = [e for e in moved if _cash_amount(e) < 0]
    total_in = _sum(cash_in, _cash_amount)
    total_out = -_sum(cash_out, _cash_amount)
    balance = cash_balance_at(ctx, data.date_to)
    open_until_end = [
        e
        for e in ctx.entries
        if e.line.occurred_on <= data.date_to and e.outstanding > 0 and e.line.role not in NON_CASH
    ]
    owed_to_us = [
        e for e in open_until_end if e.line.kind is Kind.INCOME and not _is_contra(e.line)
    ]
    we_owe = [
        e for e in open_until_end if not (e.line.kind is Kind.INCOME and not _is_contra(e.line))
    ]
    overdue = [e for e in owed_to_us if e.line.due_on is not None and e.line.due_on < data.today]
    receivables = _sum(owed_to_us, lambda e: e.outstanding)
    overdue_total = _sum(overdue, lambda e: e.outstanding)
    cash = Basis.CASH

    def signed(lines: list[Entry], sign: int) -> list[Figure]:
        return ctx.categories(_by_category(lines, _cash_amount), sign=sign)

    return [
        ctx.result("cash_in", total_in, basis=cash, included=signed(cash_in, 1)),
        ctx.result("cash_out", total_out, basis=cash, included=signed(cash_out, -1)),
        ctx.result(
            "net_cash_movement",
            total_in - total_out,
            basis=cash,
            inputs=[ctx.figure("Cash in", total_in), ctx.figure("Cash out", total_out)],
            warnings=[
                "Cash movement is not profit: it follows payment dates, unpaid sales and costs are not in it."
            ],
        ),
        ctx.result(
            "cash_balance",
            balance,
            basis=Basis.SNAPSHOT,
            inputs=[
                ctx.figure(
                    "Opening balance",
                    data.opening_cash,
                    note=f"on {data.opening_date}" if data.opening_date else None,
                ),
                ctx.figure(
                    "Cash movement since then",
                    None
                    if balance is None or data.opening_cash is None
                    else balance - data.opening_cash,
                ),
            ],
            reason="Add your opening cash balance in Settings to see this.",
        ),
        ctx.result(
            "receivables",
            receivables,
            basis=Basis.SNAPSHOT,
            inputs=[
                ctx.figure("Overdue", overdue_total),
                ctx.figure("Not yet due", receivables - overdue_total),
            ],
            included=ctx.categories(_by_category(owed_to_us, lambda e: e.outstanding)),
        ),
        ctx.result(
            "receivables_overdue",
            overdue_total,
            basis=Basis.SNAPSHOT,
            included=ctx.categories(_by_category(overdue, lambda e: e.outstanding)),
        ),
        ctx.result(
            "payables",
            _sum(we_owe, lambda e: e.outstanding),
            basis=Basis.SNAPSHOT,
            included=ctx.categories(_by_category(we_owe, lambda e: e.outstanding)),
        ),
    ]


def _net_by(entries: Iterable[Entry], key: Callable[[Line], Any]) -> dict[Any, Decimal]:
    """Net revenue per key (sales minus discounts and refunds), excluding tax."""
    totals: dict[Any, Decimal] = defaultdict(lambda: ZERO)
    for entry in entries:
        k = key(entry.line)
        if k is None:
            continue
        if _is_sale(entry.line):
            totals[k] += entry.net
        elif _is_contra(entry.line):
            totals[k] -= entry.net
    return totals


def _service_metrics(ctx: Ctx, t: Totals, receivables: Decimal) -> list[MetricResult]:
    data = ctx.data
    by_client = _net_by(ctx.period, lambda line: line.client_id)
    names = {c.id: c.name for c in data.clients}
    top = max(by_client.items(), key=lambda item: item[1], default=None)
    hourly = {s.id for s in data.services if s.hourly}
    hour_sales = [
        e
        for e in ctx.period
        if _is_sale(e.line) and e.line.service_id in hourly and e.line.quantity
    ]
    hours = _sum(hour_sales, lambda e: e.line.quantity or ZERO)
    days = Decimal((data.date_to - data.date_from).days + 1)
    nr = t.net_revenue
    return [
        ctx.result(
            "top_client_share",
            pct(top[1], nr) if top and nr > 0 else None,
            inputs=[
                ctx.figure(
                    f"Top client: {names.get(top[0], 'client')}" if top else "Top client",
                    top[1] if top else None,
                ),
                ctx.figure("Net revenue", nr),
            ],
            warnings=["More than half of revenue comes from one client."]
            if top and nr > 0 and top[1] * 2 > nr
            else [],
            reason="No sales linked to clients in this period.",
        ),
        ctx.result(
            "effective_hourly_rate",
            div(_sum(hour_sales), hours),
            inputs=[
                ctx.figure("Revenue of hourly services", _sum(hour_sales)),
                ctx.figure("Hours", hours, Unit.QUANTITY),
            ],
            reason="No hourly services with hours recorded in this period.",
        ),
        ctx.result(
            "dso",
            receivables / nr * days if nr > 0 else None,
            basis=Basis.SNAPSHOT,
            inputs=[
                ctx.figure("Receivables", receivables),
                ctx.figure("Net revenue", nr),
                ctx.figure("Days in period", days, Unit.COUNT),
            ],
            reason="No revenue in this period.",
        ),
    ]


def _quality(ctx: Ctx) -> DataQuality:
    data = ctx.data
    operating = [e for e in ctx.period if _is_operating_cost(e.line)]
    costs = _sum(operating)
    uncategorised = _sum(e for e in operating if e.line.role is Role.UNCATEGORISED)
    uncat_share = pct(uncategorised, costs) if costs > 0 else ZERO
    flagged = [e for e in ctx.period if e.line.possible_duplicate]
    all_amounts = _sum(ctx.period, lambda e: e.gross)
    dup_share = pct(_sum(flagged, lambda e: e.gross), all_amounts) if all_amounts > 0 else ZERO
    uncat_share, dup_share = uncat_share or ZERO, dup_share or ZERO

    check = data.balance_check
    if check is None:
        cash_ok, cash_value, cash_message = (
            False,
            None,
            "Check your cash: enter your real bank balance to compare.",
        )
    elif abs((data.date_to - check.checked_on).days) > CASH_CHECK_DAYS:
        cash_ok, cash_value, cash_message = (
            False,
            None,
            f"Your last cash check ({check.checked_on}) is more than {CASH_CHECK_DAYS} days from this period's end.",
        )
    elif (computed := cash_balance_at(ctx, check.checked_on)) is None:
        cash_ok, cash_value, cash_message = (
            False,
            None,
            "Add your opening cash balance so the cash check can be compared.",
        )
    else:
        difference = check.balance - computed
        tolerance = max(abs(check.balance) * CASH_TOLERANCE, Decimal(1))
        cash_ok, cash_value = abs(difference) <= tolerance, difference
        amount = ctx.round(difference, Unit.MONEY)
        cash_message = (
            "Your cash matches."
            if cash_ok
            else f"Your real balance differs from the calculated one by {amount} {data.currency}: a payment may be missing."
        )

    checks = [
        Check(
            key="uncategorised",
            label="Uncategorised costs",
            passed=uncat_share < UNCATEGORISED_LIMIT,
            value=ctx.round(uncat_share, Unit.PERCENT),
            unit=Unit.PERCENT,
            message="Few costs are uncategorised."
            if uncat_share < UNCATEGORISED_LIMIT
            else f"{ctx.round(uncat_share, Unit.PERCENT)}% of costs are in an uncategorised category. Recategorise them for accurate profit.",
        ),
        Check(
            key="duplicates",
            label="Possible duplicates",
            passed=not flagged,
            value=Decimal(len(flagged)),
            unit=Unit.COUNT,
            message="No open possible duplicates."
            if not flagged
            else f"{len(flagged)} transaction(s) may be duplicates. Review them.",
        ),
        Check(
            key="drafts",
            label="Drafts to confirm",
            passed=data.draft_count == 0,
            value=Decimal(data.draft_count),
            unit=Unit.COUNT,
            message="No drafts waiting."
            if data.draft_count == 0
            else f"{data.draft_count} draft(s) are waiting to be confirmed and don't count yet.",
        ),
        Check(
            key="cash",
            label="Cash checked",
            passed=cash_ok,
            value=ctx.round(cash_value, Unit.MONEY),
            unit=Unit.MONEY,
            message=cash_message,
        ),
    ]
    return DataQuality(
        checks=checks,
        passed=all(c.passed for c in checks),
        show_banner=uncat_share >= UNCATEGORISED_LIMIT or dup_share >= DUPLICATE_BANNER,
        warnings=list(ctx.common),
    )


def trend_report(data: EngineInput, granularity: Granularity) -> list[Bucket]:
    """The headline figures per week or month over the input's period."""
    from app.engine.trends import trends

    with localcontext() as context:
        context.prec = 28
        context.rounding = ROUND_HALF_UP
        return trends(_prepare(data), granularity)


def calculate(data: EngineInput) -> Report:
    """Every Release A metric for the period. Deterministic: same input, same report."""
    with localcontext() as context:
        context.prec = 28
        context.rounding = ROUND_HALF_UP
        ctx = _prepare(data)
        quality = _quality(ctx)
        t = _totals(ctx.period)
        pbt = t.net_revenue - t.cogs - t.opex - t.interest + t.other_income
        cash = _cash_metrics(ctx)
        sales_receivables = _sum(
            (e for e in ctx.entries if e.line.occurred_on <= data.date_to and _is_sale(e.line)),
            lambda e: e.outstanding,
        )
        metrics = [
            *_revenue_metrics(ctx, t),
            *_cost_and_profit_metrics(ctx, t, quality.passed),
            *_break_even_metrics(ctx, t),
            *_tax_metrics(ctx, t, pbt),
            *cash,
            *_service_metrics(ctx, t, sales_receivables),
        ]
        from app.engine.items import breakdowns
        from app.engine.trends import drilldowns

        rows, overhead = breakdowns(ctx, t, quality.passed)
        drill = drilldowns(ctx)
        metrics = [
            m.model_copy(update={"drilldown": drill[m.key]}) if m.key in drill else m
            for m in metrics
        ]
        return Report(
            calc_version=CALC_VERSION,
            currency=data.currency,
            date_from=data.date_from,
            date_to=data.date_to,
            basis=ctx.basis,
            metrics=metrics,
            products=rows[Dimension.PRODUCT],
            services=rows[Dimension.SERVICE],
            clients=rows[Dimension.CLIENT],
            projects=rows[Dimension.PROJECT],
            channels=rows[Dimension.CHANNEL],
            overhead=overhead,
            data_quality=quality,
        )
