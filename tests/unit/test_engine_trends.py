"""M07: trend buckets cover every day exactly once and add up to the period totals."""

import itertools
from datetime import date, timedelta
from decimal import Decimal as D  # noqa: N817

import pytest

from app.engine import calculate
from app.engine.calculate import trend_report
from app.engine.trends import Granularity, buckets
from tests.unit.engine_golden import (
    COS,
    EXP,
    INC,
    PRODUCT_MONTH,
    SERVICE_PARTIAL,
    engine_input,
    line,
)


@pytest.mark.parametrize("granularity", list(Granularity))
@pytest.mark.parametrize(
    ("start", "end"),
    [
        (date(2024, 2, 20), date(2024, 3, 10)),  # leap day inside
        (date(2025, 12, 29), date(2026, 1, 4)),  # a week across the year end
        (date(2026, 3, 31), date(2026, 3, 31)),  # one day
        (date(2025, 1, 1), date(2026, 12, 31)),
    ],
)
def test_buckets_cover_each_day_once(granularity: Granularity, start: date, end: date) -> None:
    parts = buckets(start, end, granularity)
    assert parts[0][0] == start and parts[-1][1] == end
    for (_, a_end), (b_start, _) in itertools.pairwise(parts):
        assert b_start == a_end + timedelta(days=1)  # back to back: no gap, no overlap
    if granularity is Granularity.WEEK:
        assert all(s.weekday() == 0 for s, _ in parts[1:])  # weeks start on Monday


@pytest.mark.parametrize("granularity", list(Granularity))
@pytest.mark.parametrize("scenario", [PRODUCT_MONTH[0], SERVICE_PARTIAL[0]])
def test_buckets_add_up_to_the_period_totals(granularity: Granularity, scenario: object) -> None:
    report = calculate(scenario)  # type: ignore[arg-type]
    totals = {m.key: m.value for m in report.metrics}
    parts = trend_report(scenario, granularity)  # type: ignore[arg-type]
    for key in (
        "net_revenue",
        "cogs",
        "operating_expenses",
        "gross_profit",
        "net_profit",
        "cash_in",
        "cash_out",
        "net_cash_movement",
    ):
        assert sum((b.values[key] for b in parts), D(0)) == totals[key], key


def test_boundary_days_land_in_one_bucket() -> None:
    data = engine_input(
        [
            line(INC, "100", "Sales", occurred_on=date(2026, 11, 1)),
            line(INC, "200", "Sales", occurred_on=date(2026, 11, 30)),
            line(COS, "50", "Stock", occurred_on=date(2026, 11, 2)),  # a Monday
            line(EXP, "10", "Rent", occurred_on=date(2026, 11, 1)),  # a Sunday
        ]
    )
    weeks = trend_report(data, Granularity.WEEK)
    assert weeks[0].date_from == date(2026, 11, 1) and weeks[0].date_to == date(2026, 11, 1)
    assert weeks[0].values["net_revenue"] == D("100.00") and weeks[1].values["cogs"] == D("50.00")
    assert weeks[-1].values["net_revenue"] == D("200.00")
    assert sum((w.values["net_profit"] for w in weeks), D(0)) == D("240.00")
