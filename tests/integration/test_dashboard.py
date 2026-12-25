"""M07: every KPI's drill-down lists exactly its records; trends add up to the period."""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.conftest import TokenFactory, bearer
from tests.integration.setup_helpers import API, create_business

YEAR = date.today().year - 1
PERIOD = {"dateFrom": f"{YEAR}-03-01", "dateTo": f"{YEAR}-03-31"}


@pytest.fixture
def owner(client: TestClient, make_token: TokenFactory) -> dict[str, Any]:
    token = make_token(subject="owner-a", email="a@example.com")
    create_business(client, token)
    headers = bearer(token)
    cats = client.get(f"{API}/categories", params={"limit": 200}, headers=headers).json()["items"]
    return {"headers": headers, "cats": {c["name"]: c for c in cats}}


def add(
    client: TestClient, owner: dict[str, Any], category: str, amount: str, day: str, **extra: Any
) -> dict[str, Any]:
    cat = owner["cats"][category]
    body = {
        "kind": cat["kind"],
        "categoryId": cat["id"],
        "amount": amount,
        "occurredOn": day,
        **extra,
    }
    response = client.post(f"{API}/transactions", json=body, headers=owner["headers"])
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


def test_every_kpi_drilldown_lists_exactly_its_records(
    client: TestClient, owner: dict[str, Any]
) -> None:
    def m(day: int) -> str:
        return f"{YEAR}-03-{day:02d}"

    s1 = add(client, owner, "Product sales", "1000", m(5))
    s2 = add(client, owner, "Product sales", "500", m(10), paymentStatus="unpaid", dueOn=m(12))
    r1 = add(client, owner, "Refunds given", "100", m(6))
    c1 = add(client, owner, "Inventory purchases", "300", m(7))
    e1 = add(client, owner, "Rent", "200", m(8))
    e2 = add(client, owner, "Equipment purchases", "5000", m(9))  # not a cost; cash only
    o1 = add(client, owner, "Other income", "50", m(11))
    add(client, owner, "Product sales", "999", m(12), status="draft")  # drafts never count
    add(client, owner, "Product sales", "777", f"{YEAR}-04-02")  # after the period
    x1 = add(client, owner, "Product sales", "400", f"{YEAR}-02-20", paymentStatus="unpaid")
    client.patch(  # sold in February, paid in March: cash in March only
        f"{API}/transactions/{x1['id']}",
        json={"version": x1["version"], "paymentStatus": "paid", "paidOn": m(15)},
        headers=owner["headers"],
    )

    report = client.get(f"{API}/metrics", params=PERIOD, headers=owner["headers"]).json()
    metrics = {item["key"]: item for item in report["metrics"]}
    expected = {
        "net_revenue": [s1, s2, r1],
        "cogs": [c1],
        "operating_expenses": [e1],
        "gross_profit": [s1, s2, r1, c1],
        "net_profit": [s1, s2, r1, c1, e1, o1],
        "cash_in": [s1, o1, x1],
        "cash_out": [r1, c1, e1, e2],
        "receivables": [s2],
        "receivables_overdue": [s2],
    }
    for key, records in expected.items():
        drilldown = metrics[key]["drilldown"]
        assert drilldown, key
        listed = client.get(
            f"{API}/transactions", params={**drilldown, "limit": 200}, headers=owner["headers"]
        ).json()["items"]
        assert {t["id"] for t in listed} == {r["id"] for r in records}, key
    assert metrics["payables"]["drilldown"] == {}  # nothing owed: nothing to list
    assert metrics["net_revenue"]["value"] == "1400.00"  # 1,000 + 500 - 100
    assert metrics["cash_in"]["value"] == "1450.00"  # 1,000 + 50 + 400


def test_trends_add_up_to_the_period(client: TestClient, owner: dict[str, Any]) -> None:
    for day, amount in (
        (f"{YEAR}-01-31", "100"),
        (f"{YEAR}-02-01", "200"),
        (f"{YEAR}-03-31", "300"),
    ):
        add(client, owner, "Product sales", amount, day)
    params = {"dateFrom": f"{YEAR}-01-15", "dateTo": f"{YEAR}-03-31"}
    for granularity in ("week", "month"):
        trend = client.get(
            f"{API}/metrics/trends",
            params={**params, "granularity": granularity},
            headers=owner["headers"],
        ).json()
        buckets = trend["buckets"]
        assert (
            buckets[0]["dateFrom"] == params["dateFrom"]
            and buckets[-1]["dateTo"] == params["dateTo"]
        )
        assert sum(Decimal(b["values"]["net_revenue"]) for b in buckets) == Decimal("600.00")
    monthly = client.get(
        f"{API}/metrics/trends", params={**params, "granularity": "month"}, headers=owner["headers"]
    ).json()["buckets"]
    assert [b["values"]["net_revenue"] for b in monthly] == ["100.00", "200.00", "300.00"]
    too_long = client.get(
        f"{API}/metrics/trends",
        params={"dateFrom": "2000-01-01", "dateTo": f"{YEAR}-01-01", "granularity": "week"},
        headers=owner["headers"],
    )
    assert too_long.status_code == 422


def test_bad_category_list_is_rejected(client: TestClient, owner: dict[str, Any]) -> None:
    response = client.get(
        f"{API}/transactions", params={"categoryId": "nope"}, headers=owner["headers"]
    )
    assert response.status_code == 422
