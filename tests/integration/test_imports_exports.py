"""M04: staged imports (acceptance criteria), exports and workspace deletion."""

import io
import zipfile
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.infrastructure.storage import LocalStorage
from app.modules.audit.models import AuditEvent
from app.modules.businesses.models import Business
from app.modules.privacy.service import delete_workspace
from app.modules.transactions.models import Transaction
from tests.conftest import TokenFactory, bearer
from tests.integration.setup_helpers import API, create_business

IMPORTS = f"{API}/imports"
YEAR = date.today().year - 1  # last year: always inside the allowed date window


@pytest.fixture
def owner(client: TestClient, make_token: TokenFactory) -> dict[str, Any]:
    token = make_token(subject="owner-a", email="a@example.com")
    create_business(client, token)
    categories = client.get(
        f"{API}/categories", params={"limit": 200}, headers=bearer(token)
    ).json()["items"]
    return {"headers": bearer(token), "categories": {c["name"]: c["id"] for c in categories}}


def statement(rows: int, *, bad_dates: int = 0, bad_amounts: int = 0) -> bytes:
    """A bank-style CSV: alternating sales and costs, then some broken rows."""
    lines = ["Date,Description,Amount,Party"]
    for i in range(rows):
        day = date(YEAR, 1, 1) + timedelta(days=i % 360)
        amount = f"{1000 + i}.50" if i % 2 == 0 else f"-{200 + i}"
        lines.append(f"{day:%d/%m/%Y},Item {i},{amount},Customer {i % 7}")
    lines += [f"31/02/{YEAR},Bad date {i},100," for i in range(bad_dates)]
    lines += [f"01/03/{YEAR},Bad amount {i},abc," for i in range(bad_amounts)]
    return "\n".join(lines).encode()


def upload(
    client: TestClient, owner: dict[str, Any], data: bytes, name: str = "bank.csv"
) -> dict[str, Any]:
    response = client.post(
        IMPORTS, files={"file": (name, data, "text/csv")}, headers=owner["headers"]
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def map_columns(
    client: TestClient, owner: dict[str, Any], batch_id: str, **extra: Any
) -> dict[str, Any]:
    mapping = {
        "dateColumn": "Date",
        "amountMode": "signed",
        "amountColumn": "Amount",
        "descriptionColumn": "Description",
        "counterpartyColumn": "Party",
        "defaultIncomeCategoryId": owner["categories"]["Product sales"],
        "defaultCostCategoryId": owner["categories"]["Other expenses"],
    }
    response = client.put(
        f"{IMPORTS}/{batch_id}/mapping",
        json={"mapping": mapping, **extra},
        headers=owner["headers"],
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def confirm(client: TestClient, owner: dict[str, Any], batch_id: str) -> dict[str, Any]:
    response = client.post(f"{IMPORTS}/{batch_id}/confirm", headers=owner["headers"])
    assert response.status_code == 200, response.text
    batch: dict[str, Any] = client.get(f"{IMPORTS}/{batch_id}", headers=owner["headers"]).json()
    return batch


def tx_count(client: TestClient, owner: dict[str, Any]) -> int:
    page = client.get(f"{API}/transactions", params={"limit": 1}, headers=owner["headers"])
    total: int = page.json()["total"]
    return total


def test_400_rows_import_with_summary_and_error_report(
    client: TestClient, owner: dict[str, Any]
) -> None:
    batch = upload(client, owner, statement(380, bad_dates=12, bad_amounts=8))
    assert (batch["status"], batch["totalRows"]) == ("uploaded", 400)
    assert batch["suggestedMapping"]["dateColumn"] == "Date"

    ready = map_columns(client, owner, batch["id"])
    assert ready["status"] == "ready"
    assert (ready["counts"]["valid"], ready["counts"]["rejected"], ready["counts"]["toImport"]) == (
        380,
        20,
        380,
    )

    report = client.get(f"{IMPORTS}/{batch['id']}/errors.csv", headers=owner["headers"]).text
    lines = report.strip().splitlines()
    assert lines[0].lstrip("﻿").startswith("Line,Status,Reason,Date")
    assert len(lines) == 21
    assert any("is not a date" in line for line in lines) and any(
        '"""abc"" is not an amount"' in line for line in lines
    )

    done = confirm(client, owner, batch["id"])
    assert (done["status"], done["counts"]["imported"]) == ("confirmed", 380)
    assert tx_count(client, owner) == 380
    first = client.get(
        f"{API}/transactions",
        params={"kind": "income", "limit": 1, "sort": "oldest"},
        headers=owner["headers"],
    ).json()["items"][0]
    # Rows 0 and 360 share the oldest date, so either may come first.
    assert first["source"] == "import" and first["categoryName"] == "Product sales"
    assert first["amount"] in ("1000.50", "1360.50")
    history = client.get(
        f"{API}/transactions/{first['id']}/history", headers=owner["headers"]
    ).json()
    assert history[0]["action"] == "imported"


def test_reimporting_flags_duplicates_instead_of_creating_them(
    client: TestClient, owner: dict[str, Any]
) -> None:
    data = statement(30)
    first = upload(client, owner, data)
    map_columns(client, owner, first["id"])
    confirm(client, owner, first["id"])

    again = upload(client, owner, data)
    ready = map_columns(client, owner, again["id"])
    assert (ready["counts"]["duplicate"], ready["counts"]["toImport"]) == (30, 0)

    # The user can still include one on purpose.
    rows = client.get(
        f"{IMPORTS}/{again['id']}/rows",
        params={"status": "duplicate", "limit": 1},
        headers=owner["headers"],
    ).json()
    row = rows["items"][0]
    assert row["duplicateOf"]
    client.patch(
        f"{IMPORTS}/{again['id']}/rows/{row['id']}",
        json={"include": True},
        headers=owner["headers"],
    )
    confirm(client, owner, again["id"])
    assert tx_count(client, owner) == 31


def test_duplicates_within_one_file(client: TestClient, owner: dict[str, Any]) -> None:
    rows = [f"01/01/{YEAR},Rent,-500,X", f"01/01/{YEAR},Rent,-500,x"]  # same but for letter case
    data = "\n".join(["Date,Description,Amount,Party", *rows]).encode()
    ready = map_columns(client, owner, upload(client, owner, data)["id"])
    assert (ready["counts"]["valid"], ready["counts"]["duplicate"]) == (1, 1)


def test_a_confirmed_import_reverts_as_one_batch(
    client: TestClient, owner: dict[str, Any], db: Session
) -> None:
    batch = upload(client, owner, statement(20))
    map_columns(client, owner, batch["id"])
    confirm(client, owner, batch["id"])
    summary = client.get(
        f"{API}/transactions/summary",
        params={"dateFrom": f"{YEAR}-01-01", "dateTo": f"{YEAR}-12-31"},
        headers=owner["headers"],
    ).json()
    assert summary["transactionCount"] == 20

    reverted = client.post(f"{IMPORTS}/{batch['id']}/revert", headers=owner["headers"])
    assert reverted.json()["status"] == "reverted"
    summary = client.get(
        f"{API}/transactions/summary",
        params={"dateFrom": f"{YEAR}-01-01", "dateTo": f"{YEAR}-12-31"},
        headers=owner["headers"],
    ).json()
    assert (summary["transactionCount"], summary["income"]) == (0, "0.00")
    assert (
        db.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(Transaction.archived_at.is_not(None))
        )
        == 20
    )
    assert (
        client.post(f"{IMPORTS}/{batch['id']}/revert", headers=owner["headers"]).status_code == 409
    )


def test_large_files_run_in_the_background(client: TestClient, owner: dict[str, Any]) -> None:
    batch = upload(client, owner, statement(600))
    map_columns(
        client, owner, batch["id"]
    )  # the test client runs background tasks before returning
    ready = client.get(f"{IMPORTS}/{batch['id']}", headers=owner["headers"]).json()
    assert (ready["status"], ready["processedRows"], ready["counts"]["valid"]) == (
        "ready",
        600,
        600,
    )
    assert confirm(client, owner, batch["id"])["status"] == "confirmed"
    assert tx_count(client, owner) == 600


def test_mapping_templates_are_remembered(client: TestClient, owner: dict[str, Any]) -> None:
    batch = upload(client, owner, statement(3))
    map_columns(client, owner, batch["id"], saveAs="My bank")
    templates = client.get(f"{IMPORTS}/templates", headers=owner["headers"]).json()
    saved = next(t for t in templates if t["name"] == "My bank")
    assert (
        saved["mapping"]["amountColumn"] == "Amount"
        and "defaultIncomeCategoryId" not in saved["mapping"]
    )
    assert {t["id"] for t in templates if t["preset"]} == {"bank_statement", "shopify_orders"}


def test_mapping_must_match_the_file(client: TestClient, owner: dict[str, Any]) -> None:
    batch = upload(client, owner, statement(3))
    response = client.put(
        f"{IMPORTS}/{batch['id']}/mapping",
        json={"mapping": {"dateColumn": "When", "amountMode": "signed", "amountColumn": "Amount"}},
        headers=owner["headers"],
    )
    assert response.status_code == 422
    assert "When" in response.json()["error"]["message"]


def test_imports_are_private(
    client: TestClient, owner: dict[str, Any], make_token: TokenFactory
) -> None:
    batch = upload(client, owner, statement(3))
    intruder = make_token(subject="owner-b", email="b@example.com")
    create_business(client, intruder, name="Beta Ltd")
    for method, path in [
        ("get", ""),
        ("get", "/rows"),
        ("get", "/errors.csv"),
        ("post", "/confirm"),
        ("post", "/revert"),
    ]:
        assert (
            getattr(client, method)(
                f"{IMPORTS}/{batch['id']}{path}", headers=bearer(intruder)
            ).status_code
            == 404
        )


def test_exports_are_csv_safe_and_audited(
    client: TestClient, owner: dict[str, Any], db: Session
) -> None:
    client.post(
        f"{API}/transactions",
        json={
            "kind": "income",
            "occurredOn": f"{YEAR}-05-01",
            "amount": "1500",
            "categoryId": owner["categories"]["Product sales"],
            "counterparty": '=HYPERLINK("x")',
        },
        headers=owner["headers"],
    )
    csv_text = client.get(f"{API}/exports/transactions.csv", headers=owner["headers"]).text
    assert "'=HYPERLINK" in csv_text and "1500.00" in csv_text

    zipped = client.get(f"{API}/exports/full.zip", headers=owner["headers"])
    names = set(zipfile.ZipFile(io.BytesIO(zipped.content)).namelist())
    assert {
        "business.json",
        "transactions.csv",
        "categories.csv",
        "recurring-templates.csv",
    } <= names
    assert client.get(f"{API}/exports/products.csv", headers=owner["headers"]).status_code == 200
    assert client.get(f"{API}/exports/users.csv", headers=owner["headers"]).status_code == 404
    exports = db.scalar(
        select(func.count()).select_from(AuditEvent).where(AuditEvent.action == "exported")
    )
    assert exports == 3


def test_workspace_deletion_has_a_cooling_off_period(
    client: TestClient, owner: dict[str, Any], db: Session, tmp_path: Any
) -> None:
    url = f"{API}/privacy/deletion-request"
    assert (
        client.post(url, json={"confirmName": "wrong"}, headers=owner["headers"]).status_code == 422
    )
    created = client.post(url, json={"confirmName": "alpha traders"}, headers=owner["headers"])
    assert created.status_code == 201
    assert (
        client.post(
            url, json={"confirmName": "Alpha Traders"}, headers=owner["headers"]
        ).status_code
        == 409
    )
    assert client.post(f"{url}/cancel", headers=owner["headers"]).status_code == 204
    assert client.get(url, headers=owner["headers"]).json() is None

    client.post(url, json={"confirmName": "Alpha Traders"}, headers=owner["headers"])
    business_id = db.scalar(select(Business.id))
    storage = LocalStorage(tmp_path)
    with pytest.raises(ValueError, match="cooling-off"):
        delete_workspace(db, storage, business_id, now=datetime.now(UTC))  # type: ignore[arg-type]
    deleted = delete_workspace(db, storage, business_id, now=datetime.now(UTC) + timedelta(days=8))  # type: ignore[arg-type]
    assert deleted["categories"] > 0
    assert db.scalar(select(func.count()).select_from(Business)) == 0
    # The account remains and can start again.
    assert client.get(f"{API}/users/me", headers=owner["headers"]).json()["hasBusiness"] is False


def test_uploads_are_capped_per_day(
    client: TestClient, owner: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.modules.imports.service.MAX_UPLOADS_PER_DAY", 1)
    upload(client, owner, statement(2), name="first\u202e.csv")
    second = client.post(
        IMPORTS, files={"file": ("b.csv", statement(2), "text/csv")}, headers=owner["headers"]
    )
    assert (second.status_code, second.json()["error"]["code"]) == (409, "upload_limit")
    names = [b["fileName"] for b in client.get(IMPORTS, headers=owner["headers"]).json()]
    assert names == ["first .csv"]  # control/invisible characters removed
