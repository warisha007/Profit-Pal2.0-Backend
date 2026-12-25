"""Transactions: rules, audit trail, duplicates, totals, tenancy, recurring drafts, attachments."""

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.infrastructure.storage import LocalStorage
from tests.conftest import TokenFactory, bearer
from tests.integration.setup_helpers import API, BUSINESS, create_business

TX = f"{API}/transactions"
TODAY = date.today().isoformat()  # Asia/Karachi vs UTC can differ by a day; tests avoid edges


@pytest.fixture
def owner(client: TestClient, make_token: TokenFactory) -> dict[str, Any]:
    token = make_token(subject="owner-a", email="a@example.com")
    create_business(client, token)
    categories = client.get(f"{API}/categories", params={"limit": 200}, headers=bearer(token))
    by_name = {c["name"]: c["id"] for c in categories.json()["items"]}
    return {"token": token, "headers": bearer(token), "categories": by_name}


def tx_body(owner: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    return {
        "kind": "income",
        "occurredOn": TODAY,
        "amount": "1500.50",
        "categoryId": owner["categories"]["Product sales"],
        "counterparty": "Walk-in customer",
        **overrides,
    }


def create(client: TestClient, owner: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    response = client.post(TX, json=tx_body(owner, **overrides), headers=owner["headers"])
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def test_create_and_read(client: TestClient, owner: dict[str, Any]) -> None:
    created = create(client, owner, quantity="3")
    assert (created["amount"], created["currency"], created["quantity"]) == ("1500.50", "PKR", "3")
    assert (created["status"], created["paymentStatus"], created["outstanding"]) == (
        "posted",
        "paid",
        "0.00",
    )
    assert created["categoryName"] == "Product sales"
    assert created["createdBy"] == created["updatedBy"]
    fetched = client.get(f"{TX}/{created['id']}", headers=owner["headers"]).json()
    assert fetched["id"] == created["id"]


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"amount": "10.555"}, "amount"),  # PKR has 2 decimals
        ({"amount": 10.5}, "amount"),  # floats are refused
        ({"amount": "0"}, "amount"),
        ({"kind": "expense"}, "categoryId"),  # income category on an expense
        ({"paymentStatus": "partial"}, "amountPaid"),
        ({"paymentStatus": "partial", "amountPaid": "2000"}, "amountPaid"),
        ({"paymentStatus": "paid", "amountPaid": "100"}, "amountPaid"),
        ({"occurredOn": "2091-01-01"}, "occurredOn"),
    ],
)
def test_invalid_transactions_are_refused(
    client: TestClient, owner: dict[str, Any], overrides: dict[str, Any], field: str
) -> None:
    response = client.post(TX, json=tx_body(owner, **overrides), headers=owner["headers"])
    assert response.status_code == 422, response.text
    assert field in str(response.json()["error"]["details"])


def test_partial_unpaid_and_overdue_are_derived(client: TestClient, owner: dict[str, Any]) -> None:
    past = (date.today() - timedelta(days=10)).isoformat()
    partial = create(client, owner, paymentStatus="partial", amountPaid="500", dueOn=past)
    assert (partial["outstanding"], partial["isOverdue"]) == ("1000.50", True)
    unpaid = create(client, owner, paymentStatus="unpaid", counterparty="Ali")
    assert (unpaid["outstanding"], unpaid["isOverdue"]) == ("1500.50", False)
    create(client, owner, counterparty="Paid customer")

    def ids(**params: str) -> set[str]:
        page = client.get(TX, params=params, headers=owner["headers"]).json()
        return {item["id"] for item in page["items"]}

    assert ids(payment="overdue") == {partial["id"]}
    assert ids(payment="outstanding") == {partial["id"], unpaid["id"]}
    assert ids(q="ali") == {unpaid["id"]}


def test_edits_are_audited_and_need_the_current_version(
    client: TestClient, owner: dict[str, Any]
) -> None:
    created = create(client, owner)
    url, headers = f"{TX}/{created['id']}", owner["headers"]

    edited = client.patch(
        url, json={"version": 1, "amount": "2000", "description": "Bulk order"}, headers=headers
    )
    assert edited.status_code == 200, edited.text
    assert (edited.json()["amount"], edited.json()["version"]) == ("2000.00", 2)

    stale = client.patch(url, json={"version": 1, "amount": "1"}, headers=headers)
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "version_conflict"

    history = client.get(f"{url}/history", headers=headers).json()
    assert [event["action"] for event in history] == ["updated", "created"]
    change = history[0]
    assert change["before"] == {"amount": "1500.50", "description": None}
    assert change["after"] == {"amount": "2000.00", "description": "Bulk order"}
    assert change["actorName"] == "Test Owner"


def test_archived_transactions_leave_totals_but_stay_in_history(
    client: TestClient, owner: dict[str, Any]
) -> None:
    created = create(client, owner, amount="100")
    create(client, owner, amount="900", counterparty="Other")
    headers = owner["headers"]
    assert client.get(f"{TX}/summary", headers=headers).json()["income"] == "1000.00"

    archived = client.patch(
        f"{TX}/{created['id']}", json={"version": 1, "archived": True}, headers=headers
    )
    assert archived.json()["archivedAt"] is not None
    assert client.get(f"{TX}/summary", headers=headers).json()["income"] == "900.00"
    assert client.get(TX, headers=headers).json()["total"] == 1
    assert client.get(TX, params={"includeArchived": True}, headers=headers).json()["total"] == 2
    history = client.get(f"{TX}/{created['id']}/history", headers=headers).json()
    assert history[0]["action"] == "archived"


def test_summary_is_exact(client: TestClient, owner: dict[str, Any]) -> None:
    cats = owner["categories"]
    create(client, owner, amount="1000.10")
    create(client, owner, amount="0.20", counterparty="Tiny")
    create(client, owner, kind="cost_of_sales", categoryId=cats["Packaging"], amount="300.10")
    create(
        client, owner, kind="expense", categoryId=cats["Rent"], amount="500", paymentStatus="unpaid"
    )
    summary = client.get(
        f"{TX}/summary", params={"dateFrom": TODAY, "dateTo": TODAY}, headers=owner["headers"]
    ).json()
    assert summary["income"] == "1000.30"  # 0.1 + 0.2 is exactly 0.3 here
    assert (summary["costOfSales"], summary["expenses"]) == ("300.10", "500.00")
    assert (summary["grossProfit"], summary["netProfit"]) == ("700.20", "200.20")
    assert (summary["payable"], summary["receivable"], summary["transactionCount"]) == (
        "500.00",
        "0.00",
        4,
    )


def test_possible_duplicates_are_flagged_not_blocked(
    client: TestClient, owner: dict[str, Any]
) -> None:
    first = create(client, owner)
    second = create(client, owner)  # same kind, amount, day and counterparty
    assert second["possibleDuplicateOf"] == first["id"]
    other = create(client, owner, counterparty="Someone else")
    assert other["possibleDuplicateOf"] is None

    dismissed = client.patch(
        f"{TX}/{second['id']}",
        json={"version": 1, "duplicateDismissed": True},
        headers=owner["headers"],
    )
    assert dismissed.json()["possibleDuplicateOf"] is None


def test_batch_is_all_or_nothing(client: TestClient, owner: dict[str, Any]) -> None:
    good, bad = tx_body(owner), tx_body(owner, amount="1.999")
    response = client.post(
        f"{TX}/batch",
        json={"source": "quick_entry", "items": [good, bad]},
        headers=owner["headers"],
    )
    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "items.1.amount"
    assert client.get(TX, headers=owner["headers"]).json()["total"] == 0

    saved = client.post(
        f"{TX}/batch", json={"source": "quick_entry", "items": [good]}, headers=owner["headers"]
    )
    assert saved.status_code == 201
    assert saved.json()[0]["source"] == "quick_entry"


def test_currency_locks_once_transactions_exist(client: TestClient, owner: dict[str, Any]) -> None:
    headers = owner["headers"]
    assert client.get(BUSINESS, headers=headers).json()["currencyLocked"] is False
    create(client, owner)
    assert client.get(BUSINESS, headers=headers).json()["currencyLocked"] is True
    response = client.patch(BUSINESS, json={"baseCurrency": "USD"}, headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "currency_locked"
    # Display changes are still fine.
    assert (
        client.patch(BUSINESS, json={"numberLocale": "en-IN"}, headers=headers).status_code == 200
    )


def test_transactions_are_private_to_their_business(
    client: TestClient, owner: dict[str, Any], make_token: TokenFactory
) -> None:
    created = create(client, owner)
    intruder = make_token(subject="owner-b", email="b@example.com")
    create_business(client, intruder, name="Beta Ltd")
    headers = bearer(intruder)
    url = f"{TX}/{created['id']}"
    assert client.get(url, headers=headers).status_code == 404
    assert client.patch(url, json={"version": 1, "amount": "1"}, headers=headers).status_code == 404
    assert client.get(f"{url}/history", headers=headers).status_code == 404
    assert client.get(TX, headers=headers).json()["total"] == 0
    # Nor can B book against A's category.
    stolen = client.post(TX, json=tx_body(owner), headers=headers)
    assert stolen.status_code == 404


def test_recurring_templates_create_drafts_once(client: TestClient, owner: dict[str, Any]) -> None:
    headers = owner["headers"]
    start = date.today() - timedelta(weeks=2)
    template = client.post(
        f"{API}/recurring-templates",
        json={
            "name": "Office cleaning",
            "kind": "expense",
            "categoryId": owner["categories"]["Other expenses"],
            "amount": "2500",
            "frequency": "weekly",
            "startOn": start.isoformat(),
        },
        headers=headers,
    )
    assert template.status_code == 201, template.text
    drafts = client.get(TX, params={"status": "draft"}, headers=headers).json()
    assert drafts["total"] == 3  # 2 weeks ago, 1 week ago, today
    assert (
        client.get(TX, params={"status": "draft"}, headers=headers).json()["total"] == 3
    )  # no repeats

    summary = client.get(
        f"{TX}/summary", params={"dateFrom": start.isoformat()}, headers=headers
    ).json()
    assert (summary["expenses"], summary["draftCount"]) == ("0.00", 3)  # drafts never count

    draft = drafts["items"][0]
    confirmed = client.patch(
        f"{TX}/{draft['id']}", json={"version": 1, "status": "posted"}, headers=headers
    )
    assert confirmed.json()["status"] == "posted"
    history = client.get(f"{TX}/{draft['id']}/history", headers=headers).json()
    assert [event["action"] for event in history] == ["confirmed", "generated"]

    paused = client.patch(
        f"{API}/recurring-templates/{template.json()['id']}",
        json={"active": False},
        headers=headers,
    )
    assert paused.json()["active"] is False


@pytest.fixture
def storage(app: FastAPI, tmp_path: Path) -> Path:
    app.state.storage = LocalStorage(tmp_path)
    return tmp_path


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def test_attachments_check_the_real_file_type(
    client: TestClient, owner: dict[str, Any], storage: Path
) -> None:
    created = create(client, owner)
    url, headers = f"{TX}/{created['id']}/attachments", owner["headers"]

    uploaded = client.post(
        url, files={"file": ("../../receipt.png", PNG, "image/png")}, headers=headers
    )
    assert uploaded.status_code == 201, uploaded.text
    attachment = uploaded.json()
    assert (attachment["fileName"], attachment["contentType"]) == ("receipt.png", "image/png")
    assert len(list(storage.rglob("*.png"))) == 1

    download = client.get(f"{url}/{attachment['id']}/content", headers=headers)
    assert download.content == PNG
    assert download.headers["content-type"] == "image/png"
    assert download.headers["content-disposition"].startswith("attachment;")

    fake = client.post(
        url,
        files={"file": ("invoice.pdf", b"MZ\x90 not a pdf", "application/pdf")},
        headers=headers,
    )
    assert fake.status_code == 422
    assert client.get(f"{TX}/{created['id']}", headers=headers).json()["attachmentCount"] == 1

    removed = client.patch(f"{url}/{attachment['id']}", json={"archived": True}, headers=headers)
    assert removed.status_code == 204
    assert client.get(url, headers=headers).json() == []
    assert client.get(f"{url}/{attachment['id']}/content", headers=headers).status_code == 404


def test_attachments_are_private(
    client: TestClient, owner: dict[str, Any], make_token: TokenFactory, storage: Path
) -> None:
    created = create(client, owner)
    url = f"{TX}/{created['id']}/attachments"
    attachment = client.post(
        url, files={"file": ("r.png", PNG, "image/png")}, headers=owner["headers"]
    ).json()
    intruder = make_token(subject="owner-b", email="b@example.com")
    create_business(client, intruder, name="Beta Ltd")
    assert (
        client.get(f"{url}/{attachment['id']}/content", headers=bearer(intruder)).status_code == 404
    )
    assert (
        client.post(
            url, files={"file": ("r.png", PNG, "image/png")}, headers=bearer(intruder)
        ).status_code
        == 404
    )


def test_filter_by_several_kinds(client: TestClient, owner: dict[str, Any]) -> None:
    cats = owner["categories"]
    create(client, owner)
    create(client, owner, kind="cost_of_sales", categoryId=cats["Packaging"], amount="10")
    create(client, owner, kind="expense", categoryId=cats["Rent"], amount="20")
    costs = client.get(TX, params={"kind": ["cost_of_sales", "expense"]}, headers=owner["headers"])
    assert sorted(item["kind"] for item in costs.json()["items"]) == ["cost_of_sales", "expense"]


def test_all_time_summary(client: TestClient, owner: dict[str, Any]) -> None:
    create(client, owner)
    response = client.get(
        f"{TX}/summary",
        params={"dateFrom": "1990-01-01", "dateTo": TODAY},
        headers=owner["headers"],
    )
    assert response.status_code == 200
    assert response.json()["income"] == "1500.50"


def test_recurring_templates_are_capped(
    client: TestClient, owner: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.modules.transactions.recurring.MAX_TEMPLATES", 1)
    body = {
        "name": "Rent",
        "kind": "expense",
        "categoryId": owner["categories"]["Rent"],
        "amount": "100",
        "frequency": "monthly",
        "startOn": (date.today() + timedelta(days=5)).isoformat(),
    }
    url = f"{API}/recurring-templates"
    assert client.post(url, json=body, headers=owner["headers"]).status_code == 201
    full = client.post(url, json=body, headers=owner["headers"])
    assert (full.status_code, full.json()["error"]["code"]) == (409, "list_full")
