"""M06: cost components, channels, sales orders, profit by item and the overhead rule."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.infrastructure.storage import LocalStorage
from app.modules.businesses.models import Business
from app.modules.privacy.service import delete_workspace
from tests.conftest import TokenFactory, bearer
from tests.integration.setup_helpers import API, create_business

YEAR = date.today().year - 1
DAY = f"{YEAR}-03-05"
PERIOD = {"dateFrom": f"{YEAR}-03-01", "dateTo": f"{YEAR}-03-31"}


@pytest.fixture
def shop(client: TestClient, make_token: TokenFactory) -> dict[str, Any]:
    headers = bearer(make_token(subject="owner-a", email="a@example.com"))
    create_business(client, headers["Authorization"].split()[1])
    mug = client.post(
        f"{API}/products",
        json={"name": "Mug", "unitCost": "0", "sellingPrice": "1000"},
        headers=headers,
    ).json()
    components = client.put(
        f"{API}/products/{mug['id']}/components",
        json={
            "components": [
                {"name": "Clay", "kind": "material", "amount": "200"},
                {"name": "Box", "kind": "packaging", "amount": "100"},
            ]
        },
        headers=headers,
    )
    assert components.status_code == 200, components.text
    daraz = client.post(
        f"{API}/sales-channels",
        json={"name": "Daraz", "feePercent": "10", "feeFixed": "20"},
        headers=headers,
    ).json()
    cats = client.get(f"{API}/categories", params={"limit": 200}, headers=headers).json()["items"]
    return {
        "headers": headers,
        "mug": mug["id"],
        "daraz": daraz["id"],
        "cats": {c["name"]: c for c in cats},
    }


def order_body(shop: dict[str, Any], number: str = "1001", **extra: Any) -> dict[str, Any]:
    return {
        "orderNumber": number,
        "occurredOn": DAY,
        "salesChannelId": shop["daraz"],
        "customer": "Sana",
        "lines": [
            {"productId": shop["mug"], "quantity": "3", "unitPrice": "1000", "discount": "300"}
        ],
        "shippingCharged": "200",
        "shippingCost": "250",
        "fee": "320",
        **extra,
    }


def report(client: TestClient, shop: dict[str, Any]) -> dict[str, Any]:
    response = client.get(f"{API}/metrics", params=PERIOD, headers=shop["headers"])
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def metric(row: dict[str, Any], key: str) -> str | None:
    value: str | None = next(m["value"] for m in row["metrics"] if m["key"] == key)
    return value


def test_components_set_the_unit_cost(client: TestClient, shop: dict[str, Any]) -> None:
    product = client.get(f"{API}/products", headers=shop["headers"]).json()["items"][0]
    assert product["unitCost"] == "300.00"
    assert [c["name"] for c in product["components"]] == ["Clay", "Box"]
    blocked = client.patch(
        f"{API}/products/{shop['mug']}", json={"unitCost": "5"}, headers=shop["headers"]
    )
    assert blocked.status_code == 422
    channel = client.get(f"{API}/sales-channels", headers=shop["headers"]).json()["items"][0]
    assert (channel["feePercent"], channel["feeFixed"]) == ("10", "20.00")


def test_an_order_posts_traceable_transactions(client: TestClient, shop: dict[str, Any]) -> None:
    created = client.post(f"{API}/sales-orders", json=order_body(shop), headers=shop["headers"])
    assert created.status_code == 201, created.text
    order = created.json()
    assert (order["goodsTotal"], order["lines"][0]["total"]) == ("2700.00", "2700.00")

    txs = client.get(
        f"{API}/transactions", params={"orderId": order["id"]}, headers=shop["headers"]
    ).json()
    assert txs["total"] == 5  # sale, discount, shipping charged, shipping cost, fee
    assert all(t["salesOrderId"] == order["id"] and t["source"] == "order" for t in txs["items"])
    assert all(t["salesChannelId"] == shop["daraz"] for t in txs["items"])

    (row,) = report(client, shop)["products"]
    # 3,000 sale - 300 discount + 200 shipping charged = 2,900; standard cost 3 x (200 + 100) = 900
    assert metric(row, "item_net_revenue") == "2900.00"
    # The order's shipping cost and fee are the product's own direct costs.
    assert metric(row, "item_direct_costs") == "1470.00"  # 900 + 250 + 320
    assert metric(row, "item_cogs") == "900.00"
    # Every figure in the breakdown from records lists exactly the transactions behind it.
    for figure in row["breakdown"]:
        if figure["source"] != "records":
            continue
        listed = client.get(
            f"{API}/transactions",
            params={**figure["filters"], "limit": 200},
            headers=shop["headers"],
        ).json()["items"]
        total = sum(Decimal(t["amount"]) for t in listed)
        assert abs(total) == abs(Decimal(figure["value"])), figure

    channels = {r["name"]: r for r in report(client, shop)["channels"]}
    # Channel: 2,700 goods + 200 shipping charged - 250 shipping - 320 fee
    assert metric(channels["Daraz"], "item_contribution") == "2330.00"


def test_editing_an_order_replaces_its_transactions_and_keeps_refunds(
    client: TestClient, shop: dict[str, Any]
) -> None:
    order = client.post(
        f"{API}/sales-orders", json=order_body(shop), headers=shop["headers"]
    ).json()
    refund = client.post(
        f"{API}/sales-orders/{order['id']}/refunds",
        json={"occurredOn": DAY, "amount": "900", "productId": shop["mug"], "quantity": "1"},
        headers=shop["headers"],
    )
    assert refund.status_code == 201 and refund.json()["refundsTotal"] == "900.00"
    too_much = client.post(
        f"{API}/sales-orders/{order['id']}/refunds",
        json={"occurredOn": DAY, "amount": "5000"},
        headers=shop["headers"],
    )
    assert too_much.status_code == 422

    changed = client.put(
        f"{API}/sales-orders/{order['id']}",
        json={**order_body(shop, fee="100"), "version": refund.json()["version"]},
        headers=shop["headers"],
    )
    assert changed.status_code == 200, changed.text
    live = client.get(
        f"{API}/transactions", params={"orderId": order["id"]}, headers=shop["headers"]
    ).json()
    assert live["total"] == 6  # 5 new + the refund
    history = client.get(
        f"{API}/transactions",
        params={"orderId": order["id"], "includeArchived": "true"},
        headers=shop["headers"],
    ).json()
    assert history["total"] == 11  # the first 5 are archived, not deleted

    sale = next(t for t in live["items"] if t["kind"] == "income" and t["productId"])
    blocked = client.patch(
        f"{API}/transactions/{sale['id']}",
        json={"version": sale["version"], "amount": "1"},
        headers=shop["headers"],
    )
    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "order_owned"

    stale = client.post(
        f"{API}/sales-orders/{order['id']}/cancel", json={"version": 1}, headers=shop["headers"]
    )
    assert stale.status_code == 409
    cancelled = client.post(
        f"{API}/sales-orders/{order['id']}/cancel",
        json={"version": changed.json()["version"]},
        headers=shop["headers"],
    )
    assert cancelled.json()["status"] == "cancelled"
    assert (
        client.get(
            f"{API}/transactions", params={"orderId": order["id"]}, headers=shop["headers"]
        ).json()["total"]
        == 0
    )


def test_order_numbers_and_tenancy(
    client: TestClient, shop: dict[str, Any], make_token: TokenFactory
) -> None:
    assert (
        client.post(
            f"{API}/sales-orders", json=order_body(shop), headers=shop["headers"]
        ).status_code
        == 201
    )
    again = client.post(f"{API}/sales-orders", json=order_body(shop), headers=shop["headers"])
    assert (again.status_code, again.json()["error"]["code"]) == (409, "order_number_taken")

    other = bearer(make_token(subject="owner-b", email="b@example.com"))
    create_business(client, other["Authorization"].split()[1], name="Beta")
    foreign = client.post(f"{API}/sales-orders", json=order_body(shop, "2001"), headers=other)
    assert foreign.status_code == 404  # another business's product and channel
    assert client.get(f"{API}/sales-orders", headers=other).json()["total"] == 0


def test_overhead_rule_preview_save_and_reconciliation(
    client: TestClient, shop: dict[str, Any]
) -> None:
    client.post(f"{API}/sales-orders", json=order_body(shop), headers=shop["headers"])
    rent = shop["cats"]["Rent"]
    client.post(
        f"{API}/transactions",
        json={"kind": "expense", "categoryId": rent["id"], "amount": "1000", "occurredOn": DAY},
        headers=shop["headers"],
    )
    default = client.get(f"{API}/overhead-rule", headers=shop["headers"]).json()
    assert default["isDefault"] and default["target"] == "product" and default["basis"] == "revenue"

    manual = {
        "basis": "manual",
        "target": "product",
        "manual": [{"itemId": shop["mug"], "percent": "40"}],
    }
    preview = client.post(
        f"{API}/overhead-rule/preview", params=PERIOD, json=manual, headers=shop["headers"]
    )
    assert preview.status_code == 200, preview.text
    assert (
        preview.json()["overhead"]["allocatedTotal"],
        preview.json()["overhead"]["unallocatedTotal"],
    ) == ("400.00", "600.00")
    assert client.get(f"{API}/overhead-rule", headers=shop["headers"]).json()[
        "isDefault"
    ]  # not saved

    bad = [
        {"basis": "hours", "target": "product"},
        {"basis": "revenue", "target": "project"},  # a product business
        {
            "basis": "manual",
            "target": "product",
            "manual": [{"itemId": shop["mug"], "percent": "101"}],
        },
    ]
    for body in bad:
        assert (
            client.put(f"{API}/overhead-rule", json=body, headers=shop["headers"]).status_code
            == 422
        )

    assert (
        client.put(f"{API}/overhead-rule", json=manual, headers=shop["headers"]).status_code == 200
    )
    body = report(client, shop)
    overhead = body["overhead"]
    assert overhead["isDefault"] is False and "percentage you set" in overhead["rule"]
    assert overhead["unallocatedTotal"] == "600.00"
    lines = sum(Decimal(f["value"]) for f in overhead["reconciliation"])
    profits = sum(Decimal(metric(row, "item_profit") or 0) for row in body["products"])
    assert profits + lines == Decimal(overhead["operatingProfit"])

    assert client.delete(f"{API}/overhead-rule", headers=shop["headers"]).status_code == 204
    assert client.get(f"{API}/overhead-rule", headers=shop["headers"]).json()["isDefault"]


def test_workspace_deletion_removes_m06_records(
    client: TestClient, shop: dict[str, Any], db: Session, tmp_path: Any
) -> None:
    client.post(f"{API}/sales-orders", json=order_body(shop), headers=shop["headers"])
    client.put(
        f"{API}/overhead-rule",
        json={"basis": "revenue", "target": "product"},
        headers=shop["headers"],
    )
    client.patch(
        f"{API}/business",
        json={"openingCashBalance": "0", "openingBalanceDate": f"{YEAR}-01-01"},
        headers=shop["headers"],
    )
    client.post(
        f"{API}/data-quality/balance-check",
        json={"checkedOn": DAY, "balance": "1"},
        headers=shop["headers"],
    )
    client.post(
        f"{API}/privacy/deletion-request",
        json={"confirmName": "Alpha Traders"},
        headers=shop["headers"],
    )
    business_id = db.scalar(select(Business.id))
    assert business_id is not None
    deleted = delete_workspace(
        db, LocalStorage(tmp_path), business_id, now=datetime.now(UTC) + timedelta(days=8)
    )
    assert deleted["sales_orders"] == 1 and deleted["product_cost_components"] == 2
    assert deleted["balance_checks"] == 1 and deleted["cost_allocations"] == 1
    assert db.scalar(select(func.count()).select_from(Business)) == 0
