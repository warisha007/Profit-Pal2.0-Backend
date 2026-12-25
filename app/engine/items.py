# ruff: noqa: E501, RUF001, RUF002
"""Profit by product, service, client, project and channel, and the overhead allocation.

Uses the same lines and rules as the business-level figures (calculate.py); see CALCULATIONS.md,
"Profit by item". Every cost in an item's breakdown is either a total of linked transactions
(with the filters that list them) or a configured setting, so it can always be traced.
"""

import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from app.engine.calculate import (
    HUNDRED,
    ZERO,
    Ctx,
    Entry,
    Totals,
    _is_contra,
    _is_operating_cost,
    _is_sale,
    _sum,
    _units,
    behaviour,
    div,
    pct,
)
from app.engine.models import (
    AllocationBasis,
    AllocationRule,
    Basis,
    Behaviour,
    Dimension,
    Figure,
    ItemRow,
    Kind,
    Line,
    MetricResult,
    Mode,
    Named,
    Overhead,
    Source,
    Unit,
)

FILTER_KEY = {
    Dimension.PRODUCT: "productId",
    Dimension.SERVICE: "serviceId",
    Dimension.CLIENT: "clientId",
    Dimension.PROJECT: "projectId",
    Dimension.CHANNEL: "channelId",
}
NOUN = {
    Dimension.PRODUCT: "product",
    Dimension.SERVICE: "service",
    Dimension.CLIENT: "client",
    Dimension.PROJECT: "project",
    Dimension.CHANNEL: "sales channel",
}
BASIS_WORDS = {
    AllocationBasis.REVENUE: "its share of net revenue",
    AllocationBasis.HOURS: "its share of hours sold",
    AllocationBasis.HEADCOUNT: "its share of headcount",
    AllocationBasis.MANUAL: "the percentage you set for it",
}
# Which bases make sense for which target (the API refuses the others).
VALID_BASES = {
    Dimension.PRODUCT: {AllocationBasis.REVENUE, AllocationBasis.MANUAL},
    Dimension.SERVICE: {AllocationBasis.REVENUE, AllocationBasis.HOURS, AllocationBasis.MANUAL},
    Dimension.CLIENT: {AllocationBasis.REVENUE, AllocationBasis.HOURS, AllocationBasis.MANUAL},
    Dimension.PROJECT: set(AllocationBasis),
}


def replaced_by_standard(line: Line) -> bool:
    """Plain cost of sales (e.g. stock purchases), which a product's standard cost replaces.
    Cost-of-sales lines with a role (fees, shipping, packaging) stay costs of their own."""
    return line.kind is Kind.COST_OF_SALES and line.role is None


def default_rule(mode: Mode) -> AllocationRule:
    target = Dimension.PRODUCT if mode is Mode.PRODUCT else Dimension.PROJECT
    return AllocationRule(basis=AllocationBasis.REVENUE, target=target, is_default=True)


@dataclass(slots=True)
class Item:
    id: uuid.UUID
    name: str
    sales: list[Entry] = field(default_factory=list)
    contra: list[Entry] = field(default_factory=list)
    costs: list[Entry] = field(default_factory=list)  # linked operating costs counted as direct
    replaced: list[Entry] = field(
        default_factory=list
    )  # products: recorded COGS, replaced by standard
    units: Decimal = ZERO
    missing_units: int = 0
    hours: Decimal = ZERO
    standard: list[tuple[str, Decimal]] = field(
        default_factory=list
    )  # products: (component, total)
    overhead: Decimal = ZERO

    @property
    def revenue(self) -> Decimal:
        return _sum(self.sales) - _sum(self.contra)

    @property
    def direct(self) -> Decimal:
        return sum((amount for _, amount in self.standard), ZERO) + _sum(self.costs)

    @property
    def contribution(self) -> Decimal:
        return self.revenue - self.direct

    @property
    def profit(self) -> Decimal:
        return self.contribution - self.overhead


@dataclass(slots=True)
class Context:
    ctx: Ctx
    t: Totals
    quality_ok: bool
    rule: AllocationRule
    project_client: dict[uuid.UUID, uuid.UUID | None]
    hourly: set[uuid.UUID]

    def link(self, dimension: Dimension) -> Callable[[Line], uuid.UUID | None]:
        if dimension is Dimension.PRODUCT:
            return lambda line: line.product_id
        if dimension is Dimension.SERVICE:
            return lambda line: line.service_id
        if dimension is Dimension.PROJECT:
            return lambda line: line.project_id
        if dimension is Dimension.CHANNEL:
            return lambda line: line.channel_id
        # A project's client also owns the project's lines.
        return lambda line: (
            line.client_id
            or (self.project_client.get(line.project_id) if line.project_id else None)
        )

    def is_hours(self, entry: Entry) -> bool:
        return (
            _is_sale(entry.line)
            and entry.line.service_id in self.hourly
            and entry.line.quantity is not None
        )


def _collect(
    c: Context, dimension: Dimension, listed: list[tuple[uuid.UUID, str]]
) -> dict[uuid.UUID, Item]:
    items = {item_id: Item(item_id, name) for item_id, name in listed}
    link = c.link(dimension)
    for entry in c.ctx.period:
        item = items.get(link(entry.line))  # type: ignore[arg-type]
        if item is None:
            continue
        if _is_sale(entry.line):
            item.sales.append(entry)
            if c.is_hours(entry):
                item.hours += entry.line.quantity or ZERO
        elif _is_contra(entry.line):
            item.contra.append(entry)
        elif _is_operating_cost(entry.line):
            if dimension is Dimension.PRODUCT and replaced_by_standard(entry.line):
                item.replaced.append(entry)
            else:
                item.costs.append(entry)
    for item in items.values():
        item.units, item.missing_units = _units(item.sales)
    return items


def _with_standard_cost(c: Context, items: dict[uuid.UUID, Item]) -> None:
    for product in c.ctx.data.products:
        item = items.get(product.id)
        if item is None:
            continue
        if product.components:
            item.standard = [(comp.name, item.units * comp.amount) for comp in product.components]
        elif product.unit_cost:
            item.standard = [("Unit cost", item.units * product.unit_cost)]


def _pool(c: Context, items: dict[uuid.UUID, Item]) -> list[Entry]:
    """Fixed operating costs of the period not linked to any item of the rule's target."""
    link = c.link(c.rule.target)
    chosen = set(c.rule.category_ids)
    return [
        e
        for e in c.ctx.period
        if _is_operating_cost(e.line)
        and behaviour(e.line) is Behaviour.FIXED
        and link(e.line) not in items
        and not (c.rule.target is Dimension.PRODUCT and replaced_by_standard(e.line))
        and (not chosen or e.line.category_id in chosen)
    ]


def _shares(c: Context, items: dict[uuid.UUID, Item]) -> dict[uuid.UUID, Decimal]:
    """Each item's share (0..1) of the pool under the rule; what's left stays unallocated."""
    rule, data = c.rule, c.ctx.data
    if rule.basis not in VALID_BASES[rule.target]:
        return {}
    if rule.basis is AllocationBasis.MANUAL:
        return {i: rule.manual.get(i, ZERO) / HUNDRED for i in items}
    if rule.basis is AllocationBasis.REVENUE:
        total = c.t.net_revenue
        weights = {i: max(item.revenue, ZERO) for i, item in items.items()}
    elif rule.basis is AllocationBasis.HOURS:
        total = _sum((e for e in c.ctx.period if c.is_hours(e)), lambda e: e.line.quantity or ZERO)
        weights = {i: item.hours for i, item in items.items()}
    else:
        heads = {p.id: p.headcount or ZERO for p in data.projects}
        total = sum((heads.get(i, ZERO) for i in items), ZERO)
        weights = {i: heads.get(i, ZERO) for i in items}
    if total <= 0:
        return {}
    return {i: w / total for i, w in weights.items()}


def rule_text(rule: AllocationRule, category_names: list[str]) -> str:
    noun = NOUN[rule.target]
    pool = f"Fixed costs in {', '.join(category_names)}" if rule.category_ids else "Fixed costs"
    text = f"{pool} not linked to any {noun} are shared out to each {noun} by {BASIS_WORDS[rule.basis]}."
    if rule.basis not in VALID_BASES[rule.target]:
        text += f" This basis can't be used for {noun}s, so nothing is allocated."
    return text + (" (Default rule.)" if rule.is_default else "")


def _row(c: Context, dimension: Dimension, item: Item, rule: str) -> ItemRow:
    ctx, t = c.ctx, c.t
    key = FILTER_KEY[dimension]
    mine = {key: str(item.id)}
    est = not c.quality_ok
    estimate_note = (
        [] if c.quality_ok else ["Estimate: your data hasn't passed all the checks yet."]
    )
    allocated_here = c.rule.target is dimension
    no_overhead = f"Overhead is allocated to {NOUN[c.rule.target]}s, not {NOUN[dimension]}s."
    revenue_figs = [
        *(
            ctx.records(name, amount, _cat(mine, cid))
            for (name, cid), amount in _by(item.sales).items()
        ),
        *(
            ctx.records(name, -amount, _cat(mine, cid))
            for (name, cid), amount in _by(item.contra).items()
        ),
    ]
    standard_figs = [
        ctx.figure(
            f"{name} × {_qty(item.units)} units",
            -amount,
            note="From the product's cost components",
            source=Source.SETTINGS,
            filters={key: str(item.id)},
        )
        for name, amount in item.standard
    ]
    cost_figs = [
        ctx.records(name, -amount, _cat(mine, cid))
        for (name, cid), amount in _by(item.costs).items()
    ]
    replaced_figs = [
        ctx.records(
            name,
            amount,
            _cat(mine, cid),
            note="Recorded cost of sales: the standard cost above is used instead, so it isn't counted twice",
        )
        for (name, cid), amount in _by(item.replaced).items()
    ]
    overhead_fig = ctx.figure(
        "Allocated overhead" if allocated_here else "Overhead (not allocated here)",
        -item.overhead,
        note=rule if allocated_here else no_overhead,
        source=Source.SETTINGS,
    )
    breakdown = [
        *revenue_figs,
        ctx.figure("Net revenue", item.revenue),
        *standard_figs,
        *cost_figs,
        ctx.figure("Contribution", item.contribution),
        overhead_fig,
        ctx.figure("Profit", item.profit),
    ]
    rev = item.revenue
    no_rev = "No revenue for it in this period."
    metrics: list[MetricResult] = [
        ctx.result("item_net_revenue", rev, included=revenue_figs),
        ctx.result(
            "item_revenue_share",
            pct(rev, t.net_revenue) if t.net_revenue > 0 else None,
            inputs=[ctx.figure("Its net revenue", rev), ctx.figure("Net revenue", t.net_revenue)],
            reason="No revenue in this period.",
        ),
        ctx.result(
            "item_direct_costs",
            item.direct,
            included=[*standard_figs, *cost_figs],
            excluded=replaced_figs,
        ),
        ctx.result(
            "item_contribution",
            item.contribution,
            inputs=[ctx.figure("Net revenue", rev), ctx.figure("Direct costs", item.direct)],
        ),
        ctx.result(
            "item_contribution_margin",
            pct(item.contribution, rev) if rev > 0 else None,
            reason=no_rev,
        ),
        ctx.result(
            "item_overhead",
            item.overhead,
            basis=Basis.SETTINGS,
            inputs=[overhead_fig],
            warnings=[rule if allocated_here else no_overhead],
        ),
        ctx.result(
            "item_profit", item.profit, included=breakdown, warnings=estimate_note, estimate=est
        ),
        ctx.result(
            "item_profit_margin",
            pct(item.profit, rev) if rev > 0 else None,
            reason=no_rev,
            warnings=estimate_note,
            estimate=est,
        ),
    ]
    planned: list[Figure] = []
    if dimension is Dimension.PRODUCT:
        metrics += _product_metrics(c, item, standard_figs, est, estimate_note)
        planned = _planned(c, item)
    elif dimension in (Dimension.SERVICE, Dimension.CLIENT, Dimension.PROJECT):
        metrics.append(ctx.result("item_hours", item.hours))
    return ItemRow(
        id=item.id,
        name=item.name,
        dimension=dimension,
        metrics=metrics,
        breakdown=breakdown,
        planned=planned,
    )


def _product_metrics(
    c: Context, item: Item, standard_figs: list[Figure], est: bool, estimate_note: list[str]
) -> list[MetricResult]:
    ctx = c.ctx
    product = next(p for p in ctx.data.products if p.id == item.id)
    target = ctx.data.target_margin
    price = product.selling_price if product.selling_price else div(item.revenue, item.units)
    price_basis = Basis.SETTINGS if product.selling_price else ctx.basis
    price_fig = ctx.figure(
        "Selling price" if product.selling_price else "Average net price",
        price,
        source=Source.SETTINGS if product.selling_price else Source.CALCULATED,
    )
    cost_fig = ctx.figure("Unit cost", product.unit_cost, source=Source.SETTINGS)
    warn = [f"{item.missing_units} sale(s) have no quantity."] if item.missing_units else []
    standard = sum((amount for _, amount in item.standard), ZERO)
    return [
        ctx.result("item_units", item.units, warnings=warn),
        ctx.result("item_cogs", standard, basis=Basis.SETTINGS, included=standard_figs),
        ctx.result(
            "item_margin",
            pct(price - product.unit_cost, price) if price else None,
            basis=price_basis,
            inputs=[price_fig, cost_fig],
            reason="No selling price and no sales with a quantity.",
        ),
        ctx.result(
            "item_markup",
            pct(price - product.unit_cost, product.unit_cost) if price is not None else None,
            basis=price_basis,
            inputs=[price_fig, cost_fig],
            reason="Needs a selling price and a unit cost above 0.",
        ),
        ctx.result(
            "item_target_price",
            product.unit_cost / (1 - target / HUNDRED),
            basis=Basis.SETTINGS,
            inputs=[cost_fig, ctx.figure("Target margin", target, Unit.PERCENT)],
        ),
        ctx.result(
            "item_net_profit_per_unit",
            div(item.profit, item.units),
            inputs=[
                ctx.figure("Profit", item.profit),
                ctx.figure("Units sold", item.units, Unit.QUANTITY),
            ],
            warnings=[*estimate_note, *warn],
            reason="No units sold in this period.",
            estimate=est,
        ),
    ]


def _planned(c: Context, item: Item) -> list[Figure]:
    """Per-unit margin from settings: price − cost components − each channel's fee."""
    ctx = c.ctx
    product = next(p for p in ctx.data.products if p.id == item.id)
    settings = Source.SETTINGS
    components = product.components or ([] if not product.unit_cost else None)
    figures = [ctx.figure("Selling price", product.selling_price, source=settings)]
    if components is None:
        figures.append(ctx.figure("Unit cost", -product.unit_cost, source=settings))
    else:
        figures += [
            ctx.figure(comp.name, -comp.amount, note=comp.kind.value, source=settings)
            for comp in components
        ]
    if product.selling_price is None:
        return figures
    margin = product.selling_price - product.unit_cost
    figures += [
        ctx.figure("Margin per unit", margin),
        ctx.figure("Margin", pct(margin, product.selling_price), Unit.PERCENT),
    ]
    for channel in ctx.data.channels:
        if channel.fee_percent is None and channel.fee_fixed is None:
            continue
        fee = product.selling_price * (channel.fee_percent or ZERO) / HUNDRED + (
            channel.fee_fixed or ZERO
        )
        figures.append(
            ctx.figure(
                f"After {channel.name} fees",
                margin - fee,
                note=f"Fee {ctx.round(fee, Unit.MONEY)} per unit sold alone (percent of price + fixed per order)",
                source=settings,
            )
        )
    return figures


def _by(entries: list[Entry]) -> dict[tuple[str, uuid.UUID | None], Decimal]:
    totals: dict[tuple[str, uuid.UUID | None], Decimal] = defaultdict(lambda: ZERO)
    for entry in entries:
        totals[(entry.line.category, entry.line.category_id)] += entry.net
    return dict(sorted(totals.items(), key=lambda kv: (-abs(kv[1]), kv[0][0])))


def _money(ctx: Ctx, value: Decimal) -> Decimal:
    rounded = ctx.round(value, Unit.MONEY)
    return ZERO if rounded is None else rounded


def _cat(base: dict[str, str], category_id: uuid.UUID | None) -> dict[str, str]:
    return {**base, "categoryId": str(category_id)} if category_id else dict(base)


def _qty(value: Decimal) -> str:
    return f"{value.normalize():f}"


def _listed(c: Context, dimension: Dimension) -> list[tuple[uuid.UUID, str]]:
    data = c.ctx.data
    source: dict[Dimension, Sequence[Named]] = {
        Dimension.PRODUCT: [Named(id=p.id, name=p.name) for p in data.products],
        Dimension.SERVICE: data.services,
        Dimension.CLIENT: data.clients,
        Dimension.PROJECT: data.projects,
        Dimension.CHANNEL: data.channels,
    }
    return [(item.id, item.name) for item in source[dimension]]


def breakdowns(
    ctx: Ctx, t: Totals, quality_ok: bool
) -> tuple[dict[Dimension, list[ItemRow]], Overhead]:
    data = ctx.data
    rule = data.allocation or default_rule(data.mode)
    c = Context(
        ctx=ctx,
        t=t,
        quality_ok=quality_ok,
        rule=rule,
        project_client={p.id: p.client_id for p in data.projects},
        hourly={s.id for s in data.services if s.hourly},
    )
    by_dim = {d: _collect(c, d, _listed(c, d)) for d in Dimension}
    _with_standard_cost(c, by_dim[Dimension.PRODUCT])

    target_items = by_dim[rule.target]
    pool = _pool(c, target_items)
    pool_total = _sum(pool)
    shares = _shares(c, target_items)
    for item_id, item in target_items.items():
        item.overhead = pool_total * shares.get(item_id, ZERO)
    allocated_total = sum((item.overhead for item in target_items.values()), ZERO)
    chosen = set(rule.category_ids)
    names = sorted({e.line.category for e in ctx.entries if e.line.category_id in chosen})
    text = rule_text(rule, names)

    rows = {d: [_row(c, d, item, text) for item in items.values()] for d, items in by_dim.items()}
    return rows, _overhead(c, target_items, pool, pool_total, allocated_total, text)


def _overhead(
    c: Context,
    items: dict[uuid.UUID, Item],
    pool: list[Entry],
    pool_total: Decimal,
    allocated_total: Decimal,
    text: str,
) -> Overhead:
    ctx, t, rule = c.ctx, c.t, c.rule
    noun = NOUN[rule.target]
    link = c.link(rule.target)
    operating_profit = t.net_revenue - t.cogs - t.opex
    items_profit = sum((item.profit for item in items.values()), ZERO)
    product = rule.target is Dimension.PRODUCT
    unlinked_costs = _sum(
        e
        for e in ctx.period
        if _is_operating_cost(e.line)
        and link(e.line) not in items
        and not (product and replaced_by_standard(e.line))
    )
    recorded_cogs = _sum(
        e for e in ctx.period if _is_operating_cost(e.line) and replaced_by_standard(e.line)
    )
    lines = [
        ctx.figure(
            f"Revenue not linked to any {noun}",
            t.net_revenue - sum((i.revenue for i in items.values()), ZERO),
        )
    ]
    if product:
        standard = sum((i.direct - _sum(i.costs) for i in items.values()), ZERO)
        lines.append(
            ctx.figure(
                "Standard cost used for products minus recorded stock costs",
                standard - recorded_cogs,
                note="Products use their cost components; the business total uses what was recorded",
            )
        )
    lines += [
        ctx.figure(
            f"Costs not linked to any {noun} and not in the overhead pool",
            -(unlinked_costs - pool_total),
            note="e.g. unlinked variable costs such as general ads",
        ),
        ctx.figure(
            "Overhead not allocated",
            -(pool_total - allocated_total),
            note="Left over by the rule (manual percentages under 100%, or items with no basis)",
        ),
    ]
    pool_figs = [
        ctx.records(name, amount, _cat({}, cid), note=f"Only the part not linked to a {noun}")
        for (name, cid), amount in _by(pool).items()
    ]
    return Overhead(
        target=rule.target,
        basis=rule.basis,
        rule=text,
        is_default=rule.is_default,
        pool=pool_figs,
        pool_total=_money(ctx, pool_total),
        allocated=[
            ctx.figure(item.name, item.overhead, source=Source.SETTINGS) for item in items.values()
        ],
        allocated_total=_money(ctx, allocated_total),
        unallocated_total=_money(ctx, pool_total - allocated_total),
        items_profit_total=_money(ctx, items_profit),
        reconciliation=lines,
        operating_profit=_money(ctx, operating_profit),
    )
