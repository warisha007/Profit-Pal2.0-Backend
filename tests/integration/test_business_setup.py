from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.businesses.models import BusinessProfile
from app.modules.catalog.models import Product
from tests.conftest import TokenFactory, bearer
from tests.integration.setup_helpers import API, BUSINESS, business_body, create_business, names


def test_creating_a_business_sets_up_profile_and_categories(
    client: TestClient, make_token: TokenFactory
) -> None:
    token = make_token()
    body = create_business(client, token)
    assert body["name"] == "Alpha Traders"
    assert body["businessType"] == "product"
    assert body["baseCurrency"] == "PKR"
    assert body["currencyDecimals"] == 2
    assert body["numberLocale"] == "en-PK"  # default for Pakistan
    assert body["currencyDisplay"] == "symbol"
    assert body["fiscalYearStartMonth"] == 7
    assert body["onboardingCompleted"] is False
    assert body["openingCashBalance"] is None

    me = client.get(f"{API}/users/me", headers=bearer(token)).json()
    assert me["hasBusiness"] is True
    assert me["businessRole"] == "owner"
    assert client.get(BUSINESS, headers=bearer(token)).json() == body

    income = names(client, token, "/categories", kind="income")
    cost_of_sales = names(client, token, "/categories", kind="cost_of_sales")
    assert "Product sales" in income
    assert "Inventory purchases" in cost_of_sales
    assert "Service revenue" not in income


def test_service_businesses_get_service_defaults(
    client: TestClient, make_token: TokenFactory
) -> None:
    token = make_token()
    create_business(client, token, businessType="service")
    assert "Service revenue" in names(client, token, "/categories", kind="income")
    assert "Contractors & freelancers" in names(client, token, "/categories", kind="cost_of_sales")
    assert "Inventory purchases" not in names(client, token, "/categories")


def test_an_account_has_only_one_business(client: TestClient, make_token: TokenFactory) -> None:
    token = make_token()
    create_business(client, token)
    response = client.post(BUSINESS, json=business_body(name="Second"), headers=bearer(token))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "business_already_exists"


@pytest.mark.parametrize(
    "overrides",
    [
        {"countryCode": "XX"},
        {"baseCurrency": "ABC"},
        {"timezone": "Mars/Olympus"},
        {"fiscalYearStartMonth": 13},
        {"numberLocale": "english"},
        {"name": "A"},
        {"name": "Evil‮Name"},
        {"businessType": "both"},
    ],
)
def test_setup_values_are_validated(
    client: TestClient, make_token: TokenFactory, overrides: dict[str, Any]
) -> None:
    response = client.post(BUSINESS, json=business_body(**overrides), headers=bearer(make_token()))
    assert response.status_code == 422


def test_business_endpoints_ask_for_setup_first(
    client: TestClient, make_token: TokenFactory
) -> None:
    token = make_token()
    for response in (
        client.get(BUSINESS, headers=bearer(token)),
        client.patch(BUSINESS, json={"name": "X Co"}, headers=bearer(token)),
        client.get(f"{API}/categories", headers=bearer(token)),
    ):
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "business_not_set_up"


def test_display_format_never_changes_amounts_or_currency(
    client: TestClient, db: Session, make_token: TokenFactory
) -> None:
    token = make_token()
    create_business(client, token)
    client.patch(
        BUSINESS,
        json={"openingCashBalance": "125000.50", "openingBalanceDate": "2026-07-01"},
        headers=bearer(token),
    )
    client.post(
        f"{API}/products", json={"name": "Candle", "unitCost": "450.25"}, headers=bearer(token)
    )

    response = client.patch(
        BUSINESS, json={"numberLocale": "en-US", "currencyDisplay": "code"}, headers=bearer(token)
    )
    assert response.status_code == 200
    body = response.json()
    assert (body["numberLocale"], body["currencyDisplay"]) == ("en-US", "code")
    assert (body["baseCurrency"], body["openingCashBalance"]) == ("PKR", "125000.50")

    profile = db.scalars(select(BusinessProfile)).one()
    assert (profile.base_currency, profile.opening_cash_balance) == ("PKR", Decimal("125000.50"))
    assert db.scalars(select(Product.unit_cost)).one() == Decimal("450.25")


@pytest.mark.parametrize(
    ("currency", "value", "status"),
    [
        ("PKR", "10.505", 422),
        ("PKR", "10.50", 200),
        ("JPY", "1500.5", 422),
        ("JPY", "1500", 200),
        ("KWD", "1.005", 200),
    ],
)
def test_opening_balance_decimals_follow_the_currency(
    client: TestClient, make_token: TokenFactory, currency: str, value: str, status: int
) -> None:
    token = make_token()
    create_business(client, token, baseCurrency=currency)
    response = client.patch(
        BUSINESS,
        json={"openingCashBalance": value, "openingBalanceDate": "2026-07-01"},
        headers=bearer(token),
    )
    assert response.status_code == status, response.text
    if status == 200:
        assert Decimal(response.json()["openingCashBalance"]) == Decimal(value)


def test_opening_balance_needs_a_date_and_never_a_float(
    client: TestClient, make_token: TokenFactory
) -> None:
    token = make_token()
    create_business(client, token)
    assert (
        client.patch(
            BUSINESS, json={"openingCashBalance": "500"}, headers=bearer(token)
        ).status_code
        == 422
    )
    assert (
        client.patch(
            BUSINESS,
            json={"openingCashBalance": 500.5, "openingBalanceDate": "2026-07-01"},
            headers=bearer(token),
        ).status_code
        == 422
    )
    ok = client.patch(
        BUSINESS,
        json={"openingCashBalance": "500", "openingBalanceDate": "2026-07-01"},
        headers=bearer(token),
    )
    assert ok.json()["openingCashBalance"] == "500.00"
    cleared = client.patch(
        BUSINESS,
        json={"openingCashBalance": None, "openingBalanceDate": None},
        headers=bearer(token),
    )
    assert (cleared.json()["openingCashBalance"], cleared.json()["openingBalanceDate"]) == (
        None,
        None,
    )


def test_currency_change_never_converts_and_needs_compatible_amounts(
    client: TestClient, make_token: TokenFactory
) -> None:
    token = make_token()
    create_business(client, token)
    client.post(
        f"{API}/products", json={"name": "Candle", "unitCost": "10.50"}, headers=bearer(token)
    )

    to_yen = client.patch(BUSINESS, json={"baseCurrency": "JPY"}, headers=bearer(token))
    assert to_yen.status_code == 422
    assert to_yen.json()["error"]["details"][0]["field"] == "baseCurrency"

    to_usd = client.patch(BUSINESS, json={"baseCurrency": "usd"}, headers=bearer(token))
    assert to_usd.status_code == 200
    assert to_usd.json()["baseCurrency"] == "USD"
    products = client.get(f"{API}/products", headers=bearer(token)).json()["items"]
    assert products[0]["unitCost"] == "10.50"


def test_switching_business_type_adds_defaults_and_deletes_nothing(
    client: TestClient, make_token: TokenFactory
) -> None:
    token = make_token()
    create_business(client, token)
    categories = client.get(
        f"{API}/categories", params={"limit": 200}, headers=bearer(token)
    ).json()["items"]
    packaging = next(item for item in categories if item["name"] == "Packaging")
    client.patch(
        f"{API}/categories/{packaging['id']}", json={"archived": True}, headers=bearer(token)
    )

    response = client.patch(BUSINESS, json={"businessType": "service"}, headers=bearer(token))
    assert response.json()["businessType"] == "service"
    active = names(client, token, "/categories", limit=200)
    assert {"Service revenue", "Contractors & freelancers", "Product sales"} <= set(active)
    assert "Packaging" not in active
    assert active.count("Other income") == 1


def test_onboarding_can_be_completed_once(client: TestClient, make_token: TokenFactory) -> None:
    token = make_token()
    create_business(client, token)
    for _ in range(2):
        response = client.post(f"{BUSINESS}/onboarding/complete", headers=bearer(token))
        assert response.status_code == 200
        assert response.json()["onboardingCompleted"] is True


def test_reference_data_for_the_wizard(client: TestClient, make_token: TokenFactory) -> None:
    body = client.get(f"{API}/reference", headers=bearer(make_token())).json()
    currencies = {item["code"]: item["decimals"] for item in body["currencies"]}
    assert (currencies["PKR"], currencies["JPY"], currencies["KWD"]) == (2, 0, 3)
    pakistan = next(country for country in body["countries"] if country["code"] == "PK")
    assert pakistan["name"] == "Pakistan"
    assert pakistan["timezones"] == ["Asia/Karachi"]
    assert pakistan["defaults"] == {
        "currency": "PKR",
        "timezone": "Asia/Karachi",
        "fiscalYearStartMonth": 7,
        "numberLocale": "en-PK",
    }
