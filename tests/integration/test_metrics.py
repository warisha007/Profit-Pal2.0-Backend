from datetime import date, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.conftest import TokenFactory, bearer
from tests.integration.setup_helpers import API, create_business

YEAR = date.today().year - 1  # a full past year: inside the date window, never "the future"
FROM, TO = f"{YEAR}-03-01", f"{YEAR}-03-31"
PERIOD = {"dateFrom": FROM, "dateTo": TO}


@pytest.fixture
def owner(client: TestClient, make_token: TokenFactory) -> dict[str, Any]:
    token = make_token(subject="owner-a", email="a@example.com")
    create_business(client, token)
    headers = bearer(token)
    categories = client.get(f"{API}/categories", params={"limit": 200}, headers=headers).json()
    return {"headers": headers, "categories": {c["name"]: c for c in categories["items"]}}


def add(
    client: TestClient, owner: dict[str, Any], category: str, amount: str, **fields: Any
) -> dict[str, Any]:
    cat = owner["categories"][category]
    body = {
        "kind": cat["kind"],
        "categoryId": cat["id"],
        "amount": amount,
        "occurredOn": f"{YEAR}-03-05",
        **fields,
    }
    response = client.post(f"{API}/transactions", json=body, headers=owner["headers"])
    assert response.status_code == 201, response.text
    result: dict[str, Any] = response.json()
    return result


def metrics(client: TestClient, owner: dict[str, Any], **params: Any) -> dict[str, Any]:
    response = client.get(f"{API}/metrics", params={**PERIOD, **params}, headers=owner["headers"])
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    body["byKey"] = {m["key"]: m for m in body["metrics"]}
    return body


def test_default_categories_carry_roles(owner: dict[str, Any]) -> None:
    cats = owner["categories"]
    assert cats["Rent"]["role"] == "rent" and cats["Other expenses"]["role"] == "uncategorised"
    assert cats["Refunds given"]["role"] == "refund" and cats["Refunds given"]["kind"] == "expense"
    assert cats["Equipment purchases"]["role"] == "equipment"
    assert cats["Product sales"]["role"] is None


def test_role_and_behaviour_are_editable_and_checked(
    client: TestClient, owner: dict[str, Any]
) -> None:
    software = owner["categories"]["Software & subscriptions"]
    url = f"{API}/categories/{software['id']}"
    changed = client.patch(
        url, json={"behaviour": "variable", "role": "marketing"}, headers=owner["headers"]
    )
    assert changed.status_code == 200 and changed.json()["behaviour"] == "variable"
    cleared = client.patch(url, json={"role": None}, headers=owner["headers"])
    assert cleared.json()["role"] is None and cleared.json()["behaviour"] == "variable"

    sales = owner["categories"]["Product sales"]
    wrong = client.patch(
        f"{API}/categories/{sales['id']}", json={"role": "rent"}, headers=owner["headers"]
    )
    assert wrong.status_code == 422
    fixed_income = client.post(
        f"{API}/categories",
        json={"kind": "income", "name": "Grants", "behaviour": "fixed"},
        headers=owner["headers"],
    )
    assert fixed_income.status_code == 422


def test_report_matches_the_engine_rules_end_to_end(
    client: TestClient, owner: dict[str, Any]
) -> None:
    gst = client.post(
        f"{API}/tax-rates", json={"name": "GST", "rate": "18"}, headers=owner["headers"]
    ).json()
    add(client, owner, "Product sales", "11800", taxRateId=gst["id"], quantity="10")
    add(client, owner, "Refunds given", "1180", taxRateId=gst["id"])
    add(client, owner, "Inventory purchases", "4000")
    add(client, owner, "Rent", "3000")
    add(client, owner, "Equipment purchases", "50000")
    add(client, owner, "Product sales", "999", occurredOn=f"{YEAR}-04-02")  # outside the period
    add(client, owner, "Product sales", "500", status="draft")  # drafts never count

    report = metrics(client, owner)
    m = report["byKey"]
    assert report["currency"] == "PKR" and report["basis"] == "sales_date"
    assert report["calcVersion"] == m["net_profit"]["calcVersion"] == "1.2"
    assert m["net_revenue"]["value"] == "9000.00"  # 10,000 - 1,000, tax excluded
    assert m["sales_tax_collected"]["value"] == "1620.00"
    assert m["net_profit"]["value"] == "2000.00"  # 9,000 - 4,000 - 3,000; equipment excluded
    assert m["net_profit"]["estimate"] is True
    assert any(f["label"] == "Equipment purchases" for f in m["net_profit"]["excluded"])
    assert m["cash_out"]["value"] == "58180.00"
    assert m["cash_balance"]["value"] is None and m["cash_balance"]["unavailableReason"]
    checks = {c["key"]: c for c in report["dataQuality"]["checks"]}
    assert checks["drafts"]["value"] == "1" and not checks["cash"]["passed"]

    one = client.get(f"{API}/metrics/net_revenue", params=PERIOD, headers=owner["headers"])
    assert one.status_code == 200 and one.json()["formula"] == "Gross sales − discounts − refunds"  # noqa: RUF001
    assert client.get(f"{API}/metrics/nope", headers=owner["headers"]).status_code == 404


def test_cash_follows_payment_date(client: TestClient, owner: dict[str, Any]) -> None:
    sale = add(
        client, owner, "Product sales", "1000", paymentStatus="unpaid", occurredOn=f"{YEAR}-02-20"
    )
    assert metrics(client, owner)["byKey"]["receivables"]["value"] == "1000.00"
    paid = client.patch(
        f"{API}/transactions/{sale['id']}",
        json={"version": sale["version"], "paymentStatus": "paid", "paidOn": f"{YEAR}-03-10"},
        headers=owner["headers"],
    ).json()
    assert paid["paidOn"] == f"{YEAR}-03-10"
    m = metrics(client, owner)["byKey"]
    assert m["cash_in"]["value"] == "1000.00"  # paid in March
    assert m["net_revenue"]["value"] == "0.00"  # but sold in February
    assert m["receivables"]["value"] == "0.00"

    # Marking paid without a date uses today; unpaid clears it.
    other = add(client, owner, "Product sales", "50", paymentStatus="unpaid")
    marked = client.patch(
        f"{API}/transactions/{other['id']}",
        json={"version": other["version"], "paymentStatus": "paid"},
        headers=owner["headers"],
    ).json()
    assert marked["paidOn"] is not None
    unpaid = client.patch(
        f"{API}/transactions/{other['id']}",
        json={"version": marked["version"], "paymentStatus": "unpaid"},
        headers=owner["headers"],
    ).json()
    assert unpaid["paidOn"] is None
    bad = client.post(
        f"{API}/transactions",
        json={
            "kind": "income",
            "categoryId": owner["categories"]["Product sales"]["id"],
            "amount": "5",
            "occurredOn": FROM,
            "paymentStatus": "unpaid",
            "paidOn": FROM,
        },
        headers=owner["headers"],
    )
    assert bad.status_code == 422


def test_balance_check_completes_the_data_quality(
    client: TestClient, owner: dict[str, Any]
) -> None:
    client.patch(
        f"{API}/business",
        json={"openingCashBalance": "1000", "openingBalanceDate": f"{YEAR}-03-01"},
        headers=owner["headers"],
    )
    add(client, owner, "Product sales", "500")
    check = client.post(
        f"{API}/data-quality/balance-check",
        json={"checkedOn": f"{YEAR}-03-31", "balance": "1500"},
        headers=owner["headers"],
    )
    assert check.status_code == 201, check.text
    quality = client.get(f"{API}/data-quality", params=PERIOD, headers=owner["headers"]).json()
    assert quality["passed"] is True
    assert metrics(client, owner)["byKey"]["net_profit"]["estimate"] is False

    future = (date.today() + timedelta(days=2)).isoformat()
    late = client.post(
        f"{API}/data-quality/balance-check",
        json={"checkedOn": future, "balance": "1"},
        headers=owner["headers"],
    )
    assert late.status_code == 422
    latest = client.get(f"{API}/data-quality/balance-check", headers=owner["headers"]).json()
    assert latest["balance"] == "1500.00"


def test_tax_line_must_belong_to_the_business(
    client: TestClient, owner: dict[str, Any], make_token: TokenFactory
) -> None:
    other = make_token(subject="owner-b", email="b@example.com")
    create_business(client, other, name="Beta")
    theirs = client.post(
        f"{API}/tax-rates", json={"name": "VAT", "rate": "5"}, headers=bearer(other)
    ).json()
    cat = owner["categories"]["Product sales"]
    response = client.post(
        f"{API}/transactions",
        json={
            "kind": "income",
            "categoryId": cat["id"],
            "amount": "100",
            "occurredOn": FROM,
            "taxRateId": theirs["id"],
        },
        headers=owner["headers"],
    )
    assert response.status_code == 404

    add(client, owner, "Product sales", "100")
    theirs_report = client.get(f"{API}/metrics", params=PERIOD, headers=bearer(other)).json()
    assert {m["key"]: m["value"] for m in theirs_report["metrics"]}["net_revenue"] == "0.00"


def test_period_is_validated(client: TestClient, owner: dict[str, Any]) -> None:
    backwards = client.get(
        f"{API}/metrics", params={"dateFrom": TO, "dateTo": FROM}, headers=owner["headers"]
    )
    assert backwards.status_code == 422
    default = client.get(f"{API}/metrics", headers=owner["headers"])
    assert default.status_code == 200 and default.json()["dateFrom"].endswith("-01")  # this month


def test_cash_checks_are_capped_per_day(
    client: TestClient, owner: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.modules.metrics.router.MAX_CHECKS_PER_DAY", 1)
    url, body = f"{API}/data-quality/balance-check", {"checkedOn": FROM, "balance": "-5"}
    assert client.post(url, json=body, headers=owner["headers"]).status_code == 201
    second = client.post(url, json=body, headers=owner["headers"])
    assert (second.status_code, second.json()["error"]["code"]) == (409, "check_limit")
