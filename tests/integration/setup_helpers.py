from typing import Any

from fastapi.testclient import TestClient

from tests.conftest import bearer

API = "/api/v1"
BUSINESS = f"{API}/business"


def business_body(**overrides: Any) -> dict[str, Any]:
    return {
        "name": "Alpha Traders",
        "businessType": "product",
        "countryCode": "PK",
        "timezone": "Asia/Karachi",
        "baseCurrency": "PKR",
        "fiscalYearStartMonth": 7,
        **overrides,
    }


def create_business(client: TestClient, token: str, **overrides: Any) -> dict[str, Any]:
    response = client.post(BUSINESS, json=business_body(**overrides), headers=bearer(token))
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def names(client: TestClient, token: str, path: str, **params: Any) -> list[str]:
    response = client.get(f"{API}{path}", params=params, headers=bearer(token))
    assert response.status_code == 200, response.text
    return [item["name"] for item in response.json()["items"]]
