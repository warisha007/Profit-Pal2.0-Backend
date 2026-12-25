"""M09: rule-based alerts with comparison, evidence and next step."""

from datetime import date, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.modules.alerts.rules import month_range
from tests.conftest import TokenFactory, bearer
from tests.integration.setup_helpers import API, create_business

TODAY = date.today()


@pytest.fixture
def owner(client: TestClient, make_token: TokenFactory) -> dict[str, Any]:
    token = make_token(subject="owner-a", email="a@example.com")
    create_business(client, token)
    headers = bearer(token)
    cats = client.get(f"{API}/categories", params={"limit": 200}, headers=headers).json()["items"]
    return {"headers": headers, "cats": {c["name"]: c for c in cats}}


def add(
    client: TestClient, owner: dict[str, Any], category: str, amount: str, day: date, **extra: Any
) -> dict[str, Any]:
    cat = owner["cats"][category]
    body = {
        "kind": cat["kind"],
        "categoryId": cat["id"],
        "amount": amount,
        "occurredOn": day.isoformat(),
        **extra,
    }
    response = client.post(f"{API}/transactions", json=body, headers=owner["headers"])
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


def alerts(client: TestClient, owner: dict[str, Any], **params: Any) -> dict[str, Any]:
    response = client.get(
        f"{API}/alerts", params={"refresh": "true", **params}, headers=owner["headers"]
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def by_rule(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {a["ruleKey"]: a for a in body["items"]}


def listed(client: TestClient, owner: dict[str, Any], filters: dict[str, str]) -> set[str]:
    if "tx" in filters:
        return {filters["tx"]}
    items = client.get(
        f"{API}/transactions", params={**filters, "limit": 200}, headers=owner["headers"]
    ).json()["items"]
    return {t["id"] for t in items}


def first_of(back: int, day: int = 5) -> date:
    start, end = month_range(TODAY, back)
    return min(start.replace(day=day), end)


def test_each_rule_fires_with_comparison_evidence_and_next_step(
    client: TestClient, owner: dict[str, Any]
) -> None:
    # Overdue: a sale due 10 days ago, unpaid.
    late = add(
        client,
        owner,
        "Product sales",
        "500",
        TODAY - timedelta(days=20),
        paymentStatus="unpaid",
        dueOn=(TODAY - timedelta(days=10)).isoformat(),
    )
    # Expense up: rent 100 a month for three months, then 300 last month.
    rents = [add(client, owner, "Rent", "100", first_of(back, 3 + back)) for back in (4, 3, 2)]
    rent_last = add(client, owner, "Rent", "300", first_of(1, 3))
    # Low margin and negative cash: last month 1,500 of sales (incl. the overdue 500) with 1,400
    # cost of sales (6.7% margin); the month before 1,000; more cash out than in both months.
    add(client, owner, "Product sales", "1000", first_of(2, 10))
    add(client, owner, "Inventory purchases", "1200", first_of(2, 12))
    add(client, owner, "Product sales", "1000", first_of(1, 10))
    add(client, owner, "Inventory purchases", "1400", first_of(1, 12))

    body = alerts(client, owner)
    found = by_rule(body)
    assert set(found) == {"overdue_invoice", "expense_up", "low_margin", "negative_cash"}, body[
        "heldBack"
    ]
    for alert in body["items"]:  # the acceptance rule
        assert alert["comparison"] and alert["nextStep"] and alert["nextStepLink"], alert
        assert alert["evidence"] and all(e["filters"] for e in alert["evidence"]), alert

    assert listed(client, owner, found["overdue_invoice"]["evidence"][-1]["filters"]) == {
        late["id"]
    }
    rent_evidence = found["expense_up"]["evidence"]
    assert listed(client, owner, rent_evidence[0]["filters"]) == {rent_last["id"]}
    assert listed(client, owner, rent_evidence[1]["filters"]) == {r["id"] for r in rents}
    assert "Gross margin" in found["low_margin"]["title"]  # 6.7% < 20%
    assert found["negative_cash"]["comparison"].startswith("Cash in vs cash out")


def test_thresholds_dismiss_and_feedback(client: TestClient, owner: dict[str, Any]) -> None:
    add(
        client,
        owner,
        "Product sales",
        "500",
        TODAY - timedelta(days=20),
        paymentStatus="unpaid",
        dueOn=(TODAY - timedelta(days=10)).isoformat(),
    )
    alert = by_rule(alerts(client, owner))["overdue_invoice"]

    rules = {
        r["key"]: r for r in client.get(f"{API}/alerts/rules", headers=owner["headers"]).json()
    }
    assert rules["overdue_invoice"]["threshold"] == "1.000" or rules["overdue_invoice"][
        "threshold"
    ].startswith("1")
    assert rules["low_margin"]["description"]  # every rule explains itself
    bad = client.put(
        f"{API}/alerts/rules/overdue_invoice",
        json={"enabled": True, "threshold": "999"},
        headers=owner["headers"],
    )
    assert bad.status_code == 422
    # 30 days: the 10-day-late invoice no longer counts, so the alert resolves.
    raised = client.put(
        f"{API}/alerts/rules/overdue_invoice",
        json={"enabled": True, "threshold": "30"},
        headers=owner["headers"],
    )
    assert raised.status_code == 200
    assert "overdue_invoice" not in by_rule(alerts(client, owner))
    client.put(
        f"{API}/alerts/rules/overdue_invoice",
        json={"enabled": True, "threshold": "1"},
        headers=owner["headers"],
    )
    assert "overdue_invoice" in by_rule(alerts(client, owner))

    url = f"{API}/alerts/{alert['id']}"
    assert (
        client.post(f"{url}/feedback", json={"useful": True}, headers=owner["headers"]).status_code
        == 204
    )
    assert client.post(f"{url}/dismiss", headers=owner["headers"]).json()["status"] == "dismissed"
    body = alerts(client, owner)
    assert "overdue_invoice" not in by_rule(body)  # a dismissed finding stays dismissed
    assert (body["useful"], body["answered"]) == (1, 1)
    dismissed = alerts(client, owner, status="dismissed")["items"]
    assert dismissed[0]["useful"] is True

    client.put(
        f"{API}/alerts/rules/negative_cash",
        json={"enabled": False, "threshold": "2"},
        headers=owner["headers"],
    )
    assert {
        r["key"]: r for r in client.get(f"{API}/alerts/rules", headers=owner["headers"]).json()
    }["negative_cash"]["enabled"] is False


def test_no_alerts_without_enough_data_and_tenancy(
    client: TestClient, owner: dict[str, Any], make_token: TokenFactory
) -> None:
    body = alerts(client, owner)
    assert body["items"] == []
    assert any(reason.startswith("low_margin") for reason in body["heldBack"])

    add(
        client,
        owner,
        "Product sales",
        "500",
        TODAY - timedelta(days=20),
        paymentStatus="unpaid",
        dueOn=(TODAY - timedelta(days=10)).isoformat(),
    )
    alert = by_rule(alerts(client, owner))["overdue_invoice"]
    other = bearer(make_token(subject="owner-b", email="b@example.com"))
    create_business(client, other["Authorization"].split()[1], name="Beta")
    assert client.post(f"{API}/alerts/{alert['id']}/dismiss", headers=other).status_code == 404
    assert client.get(f"{API}/alerts", headers=other).json()["items"] == []
