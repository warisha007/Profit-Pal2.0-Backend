"""M11: scenarios through the same engine on copies (never touching records); budgets."""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.transactions.models import Transaction
from tests.conftest import TokenFactory, bearer
from tests.integration.setup_helpers import API, create_business

LAST_END = date.today().replace(day=1) - timedelta(days=1)
LAST_START = LAST_END.replace(day=1)
PERIOD = {"dateFrom": LAST_START.isoformat(), "dateTo": LAST_END.isoformat()}


@pytest.fixture
def owner(client: TestClient, make_token: TokenFactory) -> dict[str, Any]:
    token = make_token(subject="owner-a", email="a@example.com")
    create_business(client, token)
    headers = bearer(token)
    cats = {
        c["name"]: c
        for c in client.get(f"{API}/categories", params={"limit": 200}, headers=headers).json()[
            "items"
        ]
    }
    for name, amount, day in (
        ("Product sales", "10000", 5),
        ("Inventory purchases", "4000", 6),
        ("Rent", "3000", 2),
    ):
        body = {
            "kind": cats[name]["kind"],
            "categoryId": cats[name]["id"],
            "amount": amount,
            "occurredOn": LAST_START.replace(day=day).isoformat(),
        }
        assert client.post(f"{API}/transactions", json=body, headers=headers).status_code == 201
    return {"headers": headers, "cats": cats}


def rows(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["key"]: r for r in result["rows"]}


def test_scenario_by_hand_and_actual_records_untouched(
    client: TestClient, owner: dict[str, Any], db: Session
) -> None:
    before = db.execute(
        select(func.count(), func.sum(Transaction.amount), func.sum(Transaction.version))
    ).one()
    assumptions = {
        "priceChangePct": "10",
        "unitCostChangePct": "-5",
        "extraStaffCost": "2000",
        "extraAdSpend": "500",
    }
    result = client.post(
        f"{API}/scenarios/run",
        json={**PERIOD, "assumptions": assumptions},
        headers=owner["headers"],
    ).json()
    r = rows(result)
    # Actual: 10,000 - 4,000 - 3,000 = 3,000.
    assert (r["net_revenue"]["actual"], r["net_profit"]["actual"]) == ("10000.00", "3000.00")
    # Scenario: revenue 11,000; COGS 3,800; costs 3,000 + 2,000 staff + 500 ads = 5,500 -> 1,700.
    assert (r["net_revenue"]["scenario"], r["cogs"]["scenario"]) == ("11000.00", "3800.00")
    assert r["operating_expenses"]["scenario"] == "5500.00"
    assert (r["net_profit"]["scenario"], r["net_profit"]["difference"]) == ("1700.00", "-1300.00")
    assert result["assumptions"][0] == "Selling prices +10% (same number of sales)"
    assert any("Extra staff cost" in a for a in result["assumptions"])
    # The acceptance rule: no actual record changed.
    db.expire_all()
    assert (
        db.execute(
            select(func.count(), func.sum(Transaction.amount), func.sum(Transaction.version))
        ).one()
        == before
    )
    actual = client.get(f"{API}/metrics", params=PERIOD, headers=owner["headers"]).json()
    assert {m["key"]: m["value"] for m in actual["metrics"]}["net_profit"] == "3000.00"


def test_save_rerun_and_validate(
    client: TestClient, owner: dict[str, Any], make_token: TokenFactory
) -> None:
    body = {"name": "Hire one person", **PERIOD, "assumptions": {"extraStaffCost": "2500"}}
    saved = client.post(f"{API}/scenarios", json=body, headers=owner["headers"])
    assert saved.status_code == 201, saved.text
    scenario_id = saved.json()["id"]
    result = client.get(f"{API}/scenarios/{scenario_id}/result", headers=owner["headers"]).json()
    assert rows(result)["net_profit"]["scenario"] == "500.00"
    assert (
        client.get(f"{API}/scenarios", headers=owner["headers"]).json()[0]["name"]
        == "Hire one person"
    )
    bad = client.post(
        f"{API}/scenarios/run",
        json={**PERIOD, "assumptions": {"priceChangePct": "-150"}},
        headers=owner["headers"],
    )
    assert bad.status_code == 422
    other = bearer(make_token(subject="owner-b", email="b@example.com"))
    create_business(client, other["Authorization"].split()[1], name="Beta")
    assert client.get(f"{API}/scenarios/{scenario_id}/result", headers=other).status_code == 404
    assert (
        client.delete(f"{API}/scenarios/{scenario_id}", headers=owner["headers"]).status_code == 204
    )
    assert client.get(f"{API}/scenarios", headers=owner["headers"]).json() == []


def test_budget_variance(client: TestClient, owner: dict[str, Any]) -> None:
    cats = owner["cats"]
    month = LAST_START.isoformat()
    items = [
        {"categoryId": cats["Rent"]["id"], "amount": "2500"},
        {"categoryId": cats["Product sales"]["id"], "amount": "12000"},
    ]
    assert (
        client.put(
            f"{API}/budgets", json={"month": month, "items": items}, headers=owner["headers"]
        ).status_code
        == 204
    )
    variance = client.get(f"{API}/budgets/variance", params=PERIOD, headers=owner["headers"]).json()
    by_name = {r["category"]: r for r in variance["rows"]}
    rent, sales = by_name["Rent"], by_name["Product sales"]
    assert (rent["budget"], rent["actual"], rent["variance"], rent["overBudget"]) == (
        "2500.00",
        "3000.00",
        "500.00",
        True,
    )
    assert Decimal(rent["variancePct"]) == Decimal("20.0")
    assert (sales["variance"], sales["overBudget"]) == ("-2000.00", True)  # income below budget
    assert by_name["Inventory purchases"]["budget"] is None
    listed = client.get(
        f"{API}/transactions", params={**rent["filters"], "limit": 50}, headers=owner["headers"]
    ).json()
    assert [t["amount"] for t in listed["items"]] == ["3000.00"]
    # Amount 0 removes a budget.
    client.put(
        f"{API}/budgets",
        json={"month": month, "items": [{"categoryId": cats["Rent"]["id"], "amount": "0"}]},
        headers=owner["headers"],
    )
    assert client.get(
        f"{API}/budgets", params={"month": month}, headers=owner["headers"]
    ).json() == [{"categoryId": cats["Product sales"]["id"], "amount": "12000.00"}]
