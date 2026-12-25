# ruff: noqa: RUF001
"""M06: profit by product, service, client, project and channel, and overhead allocation."""

import uuid
from decimal import Decimal as D  # noqa: N817

import pytest

from app.engine import calculate
from app.engine.models import (
    AllocationBasis,
    AllocationRule,
    Channel,
    Component,
    ComponentKind,
    Dimension,
    ItemRow,
    Product,
    Project,
    Report,
    Role,
)
from tests.unit.engine_golden import (
    CLIENT_A,
    COS,
    EXP,
    INC,
    P_ID,
    PRODUCT_MONTH,
    PRODUCT_RECONCILIATION,
    PROJECT_X,
    SCENARIOS,
    SERVICE_PARTIAL,
    SERVICE_RECONCILIATION,
    engine_input,
    line,
)


def _rows(report: Report, dimension: Dimension) -> list[ItemRow]:
    return {
        Dimension.PRODUCT: report.products,
        Dimension.SERVICE: report.services,
        Dimension.CLIENT: report.clients,
        Dimension.PROJECT: report.projects,
        Dimension.CHANNEL: report.channels,
    }[dimension]


def _value(row: ItemRow, key: str) -> D | None:
    return next(m.value for m in row.metrics if m.key == key)


@pytest.mark.parametrize("name", SCENARIOS)
def test_item_profits_reconcile_to_operating_profit(name: str) -> None:
    report = calculate(SCENARIOS[name][0])
    overhead = report.overhead
    assert overhead is not None
    profits = sum(
        (_value(row, "item_profit") or D(0) for row in _rows(report, overhead.target)), D(0)
    )
    lines = sum((f.value or D(0) for f in overhead.reconciliation), D(0))
    operating = next(m.value for m in report.metrics if m.key == "operating_profit")
    assert overhead.operating_profit == operating
    # Each figure is rounded on its own, so allow a cent per figure.
    assert abs(profits + lines - (operating or D(0))) <= D("0.01") * (
        len(overhead.reconciliation) + 1
    )
    assert overhead.pool_total == overhead.allocated_total + overhead.unallocated_total
    assert overhead.rule  # allocated overhead always carries its rule


def test_reconciliation_lines_by_hand() -> None:
    product = calculate(PRODUCT_MONTH[0]).overhead
    service = calculate(SERVICE_PARTIAL[0]).overhead
    assert product and service
    assert [str(f.value) for f in product.reconciliation] == PRODUCT_RECONCILIATION
    assert [str(f.value) for f in service.reconciliation] == SERVICE_RECONCILIATION
    assert (str(service.allocated_total), str(service.unallocated_total)) == ("312.50", "187.50")
    assert "share of net revenue" in service.rule and "(Default rule.)" in service.rule


def test_every_breakdown_cost_is_traceable() -> None:
    (row,) = calculate(PRODUCT_MONTH[0]).products
    for figure in row.breakdown:
        if figure.label in {"Net revenue", "Contribution", "Profit"}:
            assert figure.source == "calculated"
        elif figure.source == "records":
            assert figure.filters["productId"] == str(P_ID)
            assert figure.filters["dateFrom"] == "2026-11-01"
        else:
            assert figure.source == "settings" and figure.note  # standard cost or the rule
    labels = [f.label for f in row.breakdown]
    assert "Unit cost × 15 units" in labels and "Allocated overhead" in labels
    overhead = next(f for f in row.breakdown if f.label == "Allocated overhead")
    assert overhead.note and "share of net revenue" in overhead.note


def test_recorded_cogs_linked_to_a_product_is_not_counted_twice() -> None:
    data = engine_input(
        [
            line(INC, "1000", "Sales", product_id=P_ID, quantity=D(2)),
            line(COS, "450", "Stock", product_id=P_ID),
        ],
        products=[Product(id=P_ID, name="Mug", unit_cost=D(200))],
    )
    (row,) = calculate(data).products
    direct = next(m for m in row.metrics if m.key == "item_direct_costs")
    assert str(direct.value) == "400.00"  # standard 2 x 200, not + 450
    assert [f.label for f in direct.excluded] == ["Stock"]
    assert "isn't counted twice" in (direct.excluded[0].note or "")


def _service_with(rule: AllocationRule, *projects: Project) -> Report:
    data = SERVICE_PARTIAL[0]
    update: dict[str, object] = {"allocation": rule}
    if projects:
        update["projects"] = list(projects)
    return calculate(data.model_copy(update=update))


def test_manual_rule_leaves_the_rest_unallocated() -> None:
    rule = AllocationRule(
        basis=AllocationBasis.MANUAL, target=Dimension.PROJECT, manual={PROJECT_X: D(40)}
    )
    overhead = _service_with(rule).overhead
    assert overhead
    assert (str(overhead.allocated_total), str(overhead.unallocated_total)) == ("200.00", "300.00")


def test_headcount_rule_shares_by_team_size() -> None:
    other = uuid.UUID(int=22)
    rule = AllocationRule(basis=AllocationBasis.HEADCOUNT, target=Dimension.PROJECT)
    report = _service_with(
        rule,
        Project(id=PROJECT_X, name="Website", client_id=CLIENT_A, headcount=D(3)),
        Project(id=other, name="Audit", headcount=D(1)),
    )
    assert report.overhead
    assert {f.label: str(f.value) for f in report.overhead.allocated} == {
        "Website": "375.00",
        "Audit": "125.00",
    }
    audit = next(r for r in report.projects if r.name == "Audit")
    assert _value(audit, "item_profit") == D("-125.00")


def test_hours_rule_and_invalid_basis() -> None:
    hours = _service_with(
        AllocationRule(basis=AllocationBasis.HOURS, target=Dimension.PROJECT)
    ).overhead
    assert hours and str(hours.allocated_total) == "500.00"  # all 20 hours are on the project
    rule = AllocationRule(basis=AllocationBasis.HOURS, target=Dimension.PRODUCT)
    product_hours = calculate(PRODUCT_MONTH[0].model_copy(update={"allocation": rule})).overhead
    assert product_hours and str(product_hours.allocated_total) == "0.00"
    assert "can't be used for products" in product_hours.rule


def test_pool_can_be_limited_to_chosen_categories() -> None:
    rent_id, software_id = uuid.UUID(int=901), uuid.UUID(int=902)
    data = engine_input(
        [
            line(INC, "1000", "Sales", product_id=P_ID),
            line(EXP, "300", "Rent", role=Role.RENT, category_id=rent_id),
            line(EXP, "200", "Software", category_id=software_id),
        ],
        products=[Product(id=P_ID, name="Mug", unit_cost=D(0))],
        allocation=AllocationRule(target=Dimension.PRODUCT, category_ids=[rent_id]),
    )
    overhead = calculate(data).overhead
    assert overhead and str(overhead.pool_total) == "300.00"
    assert "Fixed costs in Rent" in overhead.rule
    # Software stays visible: a cost not linked to a product and not in the pool.
    assert str(overhead.reconciliation[-2].value) == "-200.00"


def test_channel_rows_and_planned_margin_with_fees() -> None:
    shop, market = uuid.UUID(int=51), uuid.UUID(int=52)
    clay = Component(name="Clay", kind=ComponentKind.MATERIAL, amount=D(200))
    box = Component(name="Box", kind=ComponentKind.PACKAGING, amount=D(100))
    data = engine_input(
        [
            line(INC, "2000", "Sales", product_id=P_ID, channel_id=market, quantity=D(2)),
            line(INC, "1000", "Sales", product_id=P_ID, channel_id=shop, quantity=D(1)),
            line(EXP, "240", "Marketplace fees", role=Role.PAYMENT_FEE, channel_id=market),
        ],
        products=[
            Product(
                id=P_ID, name="Mug", unit_cost=D(300), selling_price=D(1000), components=[clay, box]
            )
        ],
        channels=[
            Channel(id=market, name="Daraz", fee_percent=D(10), fee_fixed=D(20)),
            Channel(id=shop, name="Shop"),
        ],
    )
    report = calculate(data)
    channels = {r.name: {m.key: str(m.value) for m in r.metrics} for r in report.channels}
    assert channels["Daraz"]["item_net_revenue"] == "2000.00"
    assert channels["Daraz"]["item_contribution"] == "1760.00"  # 2,000 - 240 linked fees
    assert channels["Daraz"]["item_overhead"] == "0.00"
    planned = {f.label: str(f.value) for f in report.products[0].planned}
    # 1,000 - 200 clay - 100 box = 700; Daraz fee 10% x 1,000 + 20 = 120
    assert planned["Margin per unit"] == "700.00" and planned["After Daraz fees"] == "580.00"
    assert "After Shop fees" not in planned
    labels = [f.label for f in report.products[0].breakdown]
    assert "Clay × 3 units" in labels and "Box × 3 units" in labels


def test_role_costs_of_sales_stay_direct_costs() -> None:
    data = engine_input(
        [
            line(INC, "1000", "Sales", product_id=P_ID, quantity=D(2)),
            line(COS, "450", "Stock", product_id=P_ID),  # plain COGS: replaced by standard
            line(COS, "60", "Marketplace fees", role=Role.PAYMENT_FEE, product_id=P_ID),
        ],
        products=[Product(id=P_ID, name="Mug", unit_cost=D(200))],
    )
    (row,) = calculate(data).products
    assert _value(row, "item_direct_costs") == D("460.00")  # 2 x 200 standard + 60 fee


def test_order_amounts_split_exactly_by_line_value() -> None:
    from app.modules.orders.service import split

    assert split(D("100"), [D(1), D(1), D(1)], 2) == [D("33.33"), D("33.33"), D("33.34")]
    assert split(D("250"), [D(2700), D(0)], 2) == [D("250.00"), D("0.00")]
    assert split(D("10"), [D(0), D(0)], 0) == [D("5"), D("5")]
