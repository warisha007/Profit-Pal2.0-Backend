"""Behaviour shared by every per-business list, plus each list's own fields."""

from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.conftest import TokenFactory, bearer
from tests.integration.setup_helpers import API, create_business, names

LISTS: list[tuple[str, dict[str, Any]]] = [
    ("/categories", {"kind": "expense", "name": "Fuel"}),
    ("/tax-rates", {"name": "GST", "rate": "18"}),
    ("/products", {"name": "Candle", "unitCost": "120.50"}),
    ("/sales-channels", {"name": "Daraz"}),
    ("/services", {"name": "Logo design", "billingPattern": "fixed"}),
    ("/clients", {"name": "Acme Ltd"}),
    ("/projects", {"name": "Website"}),
]
LIST_IDS = [path.strip("/") for path, _ in LISTS]


@pytest.fixture
def owner(client: TestClient, make_token: TokenFactory) -> str:
    token = make_token(subject="owner-a", email="a@example.com")
    create_business(client, token)
    return token


@pytest.mark.parametrize(("path", "body"), LISTS, ids=LIST_IDS)
def test_create_rename_archive_and_restore(
    client: TestClient, owner: str, path: str, body: dict[str, Any]
) -> None:
    url, headers = f"{API}{path}", bearer(owner)
    created = client.post(url, json=body, headers=headers)
    assert created.status_code == 201, created.text
    item = created.json()
    assert body["name"] in names(client, owner, path, limit=200)

    duplicate = client.post(url, json={**body, "name": body["name"].upper()}, headers=headers)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "name_taken"

    renamed = client.patch(f"{url}/{item['id']}", json={"name": "Renamed"}, headers=headers)
    assert renamed.json()["name"] == "Renamed"

    archived = client.patch(f"{url}/{item['id']}", json={"archived": True}, headers=headers)
    assert archived.json()["archivedAt"] is not None
    assert "Renamed" not in names(client, owner, path, limit=200)
    assert "Renamed" in names(client, owner, path, limit=200, includeArchived="true")

    # The name is free again while archived; restoring the old item then clashes.
    assert client.post(url, json={**body, "name": "Renamed"}, headers=headers).status_code == 201
    restore = client.patch(f"{url}/{item['id']}", json={"archived": False}, headers=headers)
    assert restore.status_code == 409


@pytest.mark.parametrize(("path", "body"), LISTS, ids=LIST_IDS)
def test_items_are_private_to_their_business(
    client: TestClient, make_token: TokenFactory, owner: str, path: str, body: dict[str, Any]
) -> None:
    item = client.post(f"{API}{path}", json=body, headers=bearer(owner)).json()
    intruder = make_token(subject="owner-b", email="b@example.com")
    create_business(client, intruder, name="Beta Services")

    assert body["name"] not in names(client, intruder, path, limit=200)
    response = client.patch(
        f"{API}{path}/{item['id']}", json={"name": "Hijacked"}, headers=bearer(intruder)
    )
    assert response.status_code == 404
    assert body["name"] in names(client, owner, path, limit=200)


@pytest.mark.parametrize(("path", "body"), LISTS, ids=LIST_IDS)
def test_lists_need_a_business(
    client: TestClient, make_token: TokenFactory, path: str, body: dict[str, Any]
) -> None:
    response = client.post(f"{API}{path}", json=body, headers=bearer(make_token()))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "business_not_set_up"


def test_product_amounts_use_the_business_currency(client: TestClient, owner: str) -> None:
    url, headers = f"{API}/products", bearer(owner)
    assert (
        client.post(url, json={"name": "A", "unitCost": "1.505"}, headers=headers).status_code
        == 422
    )
    assert client.post(url, json={"name": "A", "unitCost": 1.5}, headers=headers).status_code == 422
    assert (
        client.post(url, json={"name": "A", "unitCost": "-1"}, headers=headers).status_code == 422
    )

    product = client.post(
        url, json={"name": "A", "unitCost": "100", "sellingPrice": "180.5"}, headers=headers
    ).json()
    assert (product["unitCost"], product["sellingPrice"]) == ("100.00", "180.50")
    cleared = client.patch(f"{url}/{product['id']}", json={"sellingPrice": None}, headers=headers)
    assert cleared.json()["sellingPrice"] is None


def test_service_rates_and_direct_costs(client: TestClient, owner: str) -> None:
    url, headers = f"{API}/services", bearer(owner)
    service = client.post(
        url,
        json={
            "name": "Audit",
            "billingPattern": "hourly",
            "defaultRate": "5000",
            "directCostPercent": "35.5",
        },
        headers=headers,
    ).json()
    assert (service["defaultRate"], service["directCostPercent"]) == ("5000.00", "35.5")
    assert (
        client.patch(
            f"{url}/{service['id']}", json={"directCostPercent": "101"}, headers=headers
        ).status_code
        == 422
    )
    assert (
        client.post(
            url, json={"name": "B", "billingPattern": "weekly"}, headers=headers
        ).status_code
        == 422
    )


def test_tax_rates_are_percentages(client: TestClient, owner: str) -> None:
    url, headers = f"{API}/tax-rates", bearer(owner)
    assert (
        client.post(url, json={"name": "GST", "rate": "17.5"}, headers=headers).json()["rate"]
        == "17.5"
    )
    assert client.post(url, json={"name": "Bad", "rate": "150"}, headers=headers).status_code == 422


def test_projects_link_only_to_own_clients(
    client: TestClient, make_token: TokenFactory, owner: str
) -> None:
    headers = bearer(owner)
    client_id = client.post(f"{API}/clients", json={"name": "Acme"}, headers=headers).json()["id"]
    project = client.post(
        f"{API}/projects", json={"name": "Site", "clientId": client_id}, headers=headers
    ).json()
    assert project["clientId"] == client_id
    unlinked = client.patch(
        f"{API}/projects/{project['id']}", json={"clientId": None}, headers=headers
    )
    assert unlinked.json()["clientId"] is None

    other = make_token(subject="owner-b", email="b@example.com")
    create_business(client, other, name="Beta Services")
    foreign_client = client.post(
        f"{API}/clients", json={"name": "Theirs"}, headers=bearer(other)
    ).json()["id"]
    response = client.post(
        f"{API}/projects", json={"name": "Steal", "clientId": foreign_client}, headers=headers
    )
    assert response.status_code == 404


def test_lists_are_paginated(client: TestClient, owner: str) -> None:
    for name in ("Daraz", "Instagram", "Website"):
        client.post(f"{API}/sales-channels", json={"name": name}, headers=bearer(owner))
    page = client.get(
        f"{API}/sales-channels", params={"limit": 2, "offset": 1}, headers=bearer(owner)
    ).json()
    assert (page["total"], page["limit"], page["offset"]) == (3, 2, 1)
    assert [item["name"] for item in page["items"]] == ["Instagram", "Website"]


def test_product_edit_checks_currency_decimals_and_clears_price(
    client: TestClient, owner: str
) -> None:
    headers = bearer(owner)
    product = client.post(
        f"{API}/products",
        json={"name": "Candle", "unitCost": "120.50", "sellingPrice": "300"},
        headers=headers,
    ).json()
    url = f"{API}/products/{product['id']}"

    too_precise = client.patch(url, json={"unitCost": "1.555"}, headers=headers)
    assert too_precise.status_code == 422
    assert too_precise.json()["error"]["details"][0]["field"] == "unitCost"

    edited = client.patch(url, json={"unitCost": "99.99", "sellingPrice": None}, headers=headers)
    assert edited.status_code == 200, edited.text
    assert edited.json()["unitCost"] == "99.99"
    assert edited.json()["sellingPrice"] is None


def test_service_edit_changes_billing_rate_and_direct_cost(client: TestClient, owner: str) -> None:
    headers = bearer(owner)
    service = client.post(
        f"{API}/services", json={"name": "Logo design", "billingPattern": "fixed"}, headers=headers
    ).json()
    url = f"{API}/services/{service['id']}"

    assert client.patch(url, json={"defaultRate": "10.001"}, headers=headers).status_code == 422
    edited = client.patch(
        url,
        json={"billingPattern": "retainer", "defaultRate": "50000", "directCostPercent": "12.5"},
        headers=headers,
    ).json()
    assert edited["billingPattern"] == "retainer"
    assert edited["defaultRate"] == "50000.00"
    assert edited["directCostPercent"] == "12.5"

    cleared = client.patch(
        url, json={"defaultRate": None, "directCostPercent": None}, headers=headers
    ).json()
    assert cleared["defaultRate"] is None
    assert cleared["directCostPercent"] is None


def test_tax_rate_edit(client: TestClient, owner: str) -> None:
    headers = bearer(owner)
    tax = client.post(f"{API}/tax-rates", json={"name": "GST", "rate": "17"}, headers=headers)
    url = f"{API}/tax-rates/{tax.json()['id']}"
    edited = client.patch(url, json={"name": "GST (standard)", "rate": "18"}, headers=headers)
    assert edited.status_code == 200, edited.text
    assert (edited.json()["name"], edited.json()["rate"]) == ("GST (standard)", "18")
    assert client.patch(url, json={"rate": "101"}, headers=headers).status_code == 422


@pytest.mark.parametrize(("path", "body"), LISTS, ids=LIST_IDS)
def test_lists_have_a_size_cap(
    client: TestClient, owner: str, monkeypatch: pytest.MonkeyPatch, path: str, body: dict[str, Any]
) -> None:
    url, headers = f"{API}{path}", bearer(owner)
    existing = client.get(url, params={"includeArchived": True}, headers=headers).json()["total"]
    monkeypatch.setattr("app.shared.lists.MAX_ITEMS_PER_LIST", existing + 1)

    assert client.post(url, json=body, headers=headers).status_code == 201
    full = client.post(url, json={**body, "name": "One too many"}, headers=headers)
    assert full.status_code == 409
    assert full.json()["error"]["code"] == "list_full"
