import ast
import random
from datetime import date
from decimal import Decimal as D  # noqa: N817
from pathlib import Path

import pytest

from app.engine import CALC_VERSION, calculate
from app.engine.definitions import SPECS
from app.engine.models import BalanceCheck, EngineInput, Report, Role
from tests.unit.engine_golden import (
    CLIENT_ROWS,
    COS,
    EXP,
    INC,
    MULTI_CURRENCY,
    PRODUCT_MONTH,
    PRODUCT_ROW,
    PROJECT_ROW,
    SCENARIOS,
    SERVICE_PARTIAL,
    engine_input,
    line,
)

TOP_LEVEL = {key for key, spec in SPECS.items() if spec.family != "item"}


def values(metrics: list) -> dict[str, str | None]:  # type: ignore[type-arg]
    return {m.key: None if m.value is None else str(m.value) for m in metrics}


@pytest.mark.parametrize("name", SCENARIOS)
def test_golden_scenario(name: str) -> None:
    data, expected = SCENARIOS[name]
    assert isinstance(expected, dict)
    assert set(expected) == TOP_LEVEL  # every Release A metric is checked in every scenario
    report = calculate(data)
    assert values(report.metrics) == expected
    for metric in report.metrics:
        assert metric.calc_version == CALC_VERSION
        assert (metric.value is None) == (metric.unavailable_reason is not None)


def test_product_row() -> None:
    report = calculate(PRODUCT_MONTH[0])
    (row,) = report.products
    assert values(row.metrics) == PRODUCT_ROW


def test_client_and_project_rows() -> None:
    report = calculate(SERVICE_PARTIAL[0])
    assert {row.name: values(row.metrics) for row in report.clients} == CLIENT_ROWS
    (project,) = report.projects
    assert values(project.metrics) == PROJECT_ROW


def test_detail_lists_inclusions_exclusions_and_basis() -> None:
    report = calculate(PRODUCT_MONTH[0])
    metrics = {m.key: m for m in report.metrics}
    net = metrics["net_profit"]
    assert net.estimate  # no cash check yet
    assert net.basis == "sales_date" and net.formula_id == "net_profit.v1"
    excluded = {f.label: f.note for f in net.excluded}
    assert "not a cost of this period" in (excluded["Laptop"] or "")
    assert "below" in (excluded["Interest"] or "")
    revenue = metrics["net_revenue"]
    assert {f.label for f in revenue.excluded} == {
        "Other income",
        "Sales tax inside sales",
        "Payment fees",
    } - {"Payment fees"}  # no fees this month
    assert [f.label for f in revenue.inputs] == ["Gross sales", "Discounts", "Refunds"]
    assert metrics["cash_in"].basis == "cash"
    assert metrics["receivables"].basis == "snapshot"


def test_payment_fees_are_deducted_once() -> None:
    data = engine_input(
        [line(INC, "1000", "Sales"), line(EXP, "30", "Card fees", role=Role.PAYMENT_FEE)]
    )
    metrics = values(calculate(data).metrics)
    assert metrics["net_revenue"] == "1000.00"  # not taken off revenue...
    assert metrics["variable_costs"] == "30.00"  # ...but a variable cost
    assert metrics["net_profit"] == "970.00"


def test_missing_exchange_rate_is_warned_on_money_figures() -> None:
    report = calculate(MULTI_CURRENCY[0])
    net = next(m for m in report.metrics if m.key == "net_revenue")
    assert any("EUR have no exchange rate" in w for w in net.warnings)
    assert report.data_quality.warnings == net.warnings[:1]


def test_same_input_same_output_in_any_order() -> None:
    data, _ = PRODUCT_MONTH
    first = calculate(data)
    shuffled = list(data.lines)
    random.Random(7).shuffle(shuffled)  # noqa: S311 - a fixed test order
    again = calculate(data.model_copy(update={"lines": shuffled}))
    assert first == again == calculate(data)


def test_rounding_is_half_up_on_the_final_value_only() -> None:
    # Three sales of 0.005 each: rounding each first would give 0.03; full precision gives 0.015
    # which rounds half up to 0.02.
    data = engine_input([line(INC, "0.005", "Sales") for _ in range(3)])
    assert values(calculate(data).metrics)["net_revenue"] == "0.02"


def _passing(report_input: EngineInput) -> Report:
    return calculate(report_input)


def test_data_quality_checks_and_estimate_label() -> None:
    base = [line(INC, "1000", "Sales"), line(EXP, "100", "Rent", role=Role.RENT)]
    good = engine_input(
        base,
        opening_cash=D(0),
        opening_date=date(2026, 11, 1),
        balance_check=BalanceCheck(checked_on=date(2026, 11, 28), balance=D(900)),
    )
    report = calculate(good)
    assert report.data_quality.passed, [c.message for c in report.data_quality.checks]
    assert not next(m for m in report.metrics if m.key == "net_profit").estimate

    messy = engine_input(
        [
            *base,
            line(EXP, "50", "Other expenses", role=Role.UNCATEGORISED),
            line(INC, "1000", "Sales", possible_duplicate=True),
        ],
        draft_count=2,
        opening_cash=D(0),
        opening_date=date(2026, 11, 1),
        balance_check=BalanceCheck(checked_on=date(2026, 11, 28), balance=D(500)),
    )
    quality = calculate(messy).data_quality
    checks = {c.key: c for c in quality.checks}
    assert not quality.passed and quality.show_banner
    assert str(checks["uncategorised"].value) == "33.3"  # 50 / 150
    assert str(checks["duplicates"].value) == "1" and str(checks["drafts"].value) == "2"
    assert str(checks["cash"].value) == "-1350.00"  # 500 real vs 1,850 calculated
    assert "a payment may be missing" in checks["cash"].message


def test_cash_check_far_from_period_end_does_not_pass() -> None:
    data = engine_input(
        [],
        opening_cash=D(0),
        opening_date=date(2026, 1, 1),
        balance_check=BalanceCheck(checked_on=date(2026, 9, 1), balance=D(0)),
    )
    check = next(c for c in calculate(data).data_quality.checks if c.key == "cash")
    assert not check.passed and "more than 31 days" in check.message


def test_variable_costs_above_revenue_cannot_break_even() -> None:
    data = engine_input(
        [
            line(INC, "1000", "Sales", quantity=D(1)),
            line(COS, "1200", "Stock"),
            line(EXP, "100", "Rent", role=Role.RENT),
        ]
    )
    metric = next(m for m in calculate(data).metrics if m.key == "break_even_revenue")
    assert metric.value is None
    assert "no amount of sales breaks even" in (metric.unavailable_reason or "")


def test_engine_has_no_database_or_http_imports() -> None:
    forbidden = (
        "sqlalchemy",
        "fastapi",
        "httpx",
        "requests",
        "psycopg",
        "app.modules",
        "app.infrastructure",
    )
    for path in Path("app/engine").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            for name in names:
                assert not name.startswith(forbidden), f"{path} imports {name}"
