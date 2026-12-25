"""Quick entry: rules first, AI only for the rest, and nothing invented or saved."""

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.quick_entry.ai import AiUnavailableError
from app.modules.quick_entry.models import QuickEntryLog
from tests.conftest import TokenFactory, bearer
from tests.integration.setup_helpers import API, create_business

PARSE = f"{API}/quick-entry/parse"


class FakeAi:
    """Stands in for the provider chain; records what it was asked."""

    def __init__(self, entries: list[dict[str, Any]] | None = None, *, fail: bool = False) -> None:
        self.entries = entries or []
        self.fail = fail
        self.calls: list[str] = []

    @property
    def available(self) -> bool:
        return True

    def extract(self, system: str, user: str, accept: Any = None) -> tuple[str, dict[str, Any]]:
        self.calls.append(user)
        if self.fail:
            raise AiUnavailableError
        reply = {"entries": self.entries}
        if accept is not None and not accept(reply):
            raise AiUnavailableError
        return "fake:model", reply


@pytest.fixture
def headers(client: TestClient, make_token: TokenFactory) -> dict[str, str]:
    token = make_token(subject="owner-a", email="a@example.com")
    create_business(client, token)
    client.post(f"{API}/products", json={"name": "xyz", "unitCost": "50"}, headers=bearer(token))
    return bearer(token)


def parse(client: TestClient, headers: dict[str, str], text: str) -> dict[str, Any]:
    response = client.post(PARSE, json={"text": text}, headers=headers)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def test_rules_read_the_note_without_ai(
    client: TestClient, app: FastAPI, headers: dict[str, str]
) -> None:
    ai = FakeAi()
    app.state.extractor = ai
    body = parse(
        client,
        headers,
        "today i delivered 5 orders of xyz amount 123, raw material cost 123 and shipping was 123",
    )
    sale, material, shipping = body["entries"]
    assert (sale["kind"], sale["amount"], sale["quantity"], sale["productName"]) == (
        "income",
        "123.00",
        "5",
        "xyz",
    )
    assert [option["amount"] for option in sale["question"]["options"]] == ["123.00", "615.00"]
    assert (material["categoryName"], shipping["categoryName"]) == (
        "Inventory purchases",
        "Shipping & delivery",
    )
    assert (body["usedAi"], body["unparsed"], ai.calls) == (False, [], [])
    # Nothing is saved until the user confirms.
    assert client.get(f"{API}/transactions", headers=headers).json()["total"] == 0


def test_ai_sees_the_whole_note_and_cannot_invent_or_repeat(
    client: TestClient, app: FastAPI, headers: dict[str, str]
) -> None:
    ai = FakeAi(
        [
            {
                "kind": "expense",
                "amount": "5000",
                "category": "Rent",
                "text": "rent 5000",
            },  # repeat
            {"kind": "expense", "amount": "50", "category": "Other expenses", "text": "tip 50"},
            {"kind": "income", "amount": "99999", "category": "Product sales", "text": "invented"},
        ]
    )
    app.state.extractor = ai
    body = parse(client, headers, "rent 5000 and gave the helper something, tip 50")
    assert len(ai.calls) == 1
    notes = ai.calls[0].split("Notes:")[1]
    assert "rent 5000" in notes  # the whole note, for context
    assert "Already recorded (do not repeat): expense 5000" in notes
    amounts = sorted((entry["parsedBy"], entry["amount"]) for entry in body["entries"])
    # 5000 is not repeated; 99999 was never written in the note, so it is dropped.
    assert amounts == [("ai", "50.00"), ("rules", "5000.00")]
    assert body["usedAi"] is True


def test_ai_failure_leaves_the_part_for_the_user(
    client: TestClient, app: FastAPI, headers: dict[str, str]
) -> None:
    app.state.extractor = FakeAi(fail=True)
    body = parse(client, headers, "paid rs 500 out of rs 1000 for ads")
    assert body["entries"] == []
    assert body["unparsed"] == ["paid rs 500 out of rs 1000 for ads"]
    assert "couldn't read it right now" in body["notes"][0]


def test_daily_ai_limit(
    client: TestClient,
    app: FastAPI,
    headers: dict[str, str],
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ai = FakeAi([{"kind": "expense", "amount": "500", "category": "Rent", "text": "x"}])
    app.state.extractor = ai
    monkeypatch.setattr(app.state.settings, "ai_daily_limit_per_business", 1)
    hard = "paid rs 500 out of rs 1000 for ads"
    parse(client, headers, hard)
    limited = parse(client, headers, hard)
    assert len(ai.calls) == 1
    assert "limit" in limited["notes"][0]
    assert (
        db.scalar(select(func.count()).select_from(QuickEntryLog)) == 2
    )  # every request is logged


def test_note_text_is_validated(client: TestClient, headers: dict[str, str]) -> None:
    for text in ["", "rent 500‮"]:
        assert client.post(PARSE, json={"text": text}, headers=headers).status_code == 422
    # Too long: refused by validation, or earlier by the request size limit.
    assert client.post(PARSE, json={"text": "x" * 2001}, headers=headers).status_code in {413, 422}
    assert (
        client.post(PARSE, json={"text": "rent 500\nbills 200"}, headers=headers).status_code == 200
    )
