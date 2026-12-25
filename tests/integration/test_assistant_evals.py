"""M10 eval suite: known-answer questions on a fixed dataset. Run on every prompt or tool change
(it runs with the normal test suite). The model is faked so results are deterministic: an
honest model, one that invents a number, and none at all."""

from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules.assistant.service import PROMPT_VERSION
from app.modules.platform.service import SETTINGS
from app.modules.quick_entry.ai import AiUnavailableError
from app.modules.quick_entry.router import get_extractor
from tests.conftest import TokenFactory, bearer
from tests.integration.setup_helpers import API, create_business

TODAY = date.today()
LAST = (TODAY.replace(day=1) - timedelta(days=1)).replace(day=10)  # a day last month


class FakeModel:
    """Phrases from the facts it is given (honest), or adds an invented figure (liar)."""

    def __init__(self, mode: str) -> None:
        self.mode = mode

    @property
    def available(self) -> bool:
        return self.mode != "none"

    def extract(
        self, system: str, user: str, accept: Callable[[dict[str, Any]], bool] | None = None
    ) -> tuple[str, dict[str, Any]]:
        if self.mode == "none":
            raise AiUnavailableError
        if "Classify" in system:
            return "fake", {"intent": "pnl"}
        import json

        facts = json.loads(user)["facts"]
        text = " ".join(f"{f['label']} was {f['shown']}." for f in facts[:2])
        if self.mode == "liar":
            text += " That is about 99999 more than usual."
        return "fake", {"answer": text}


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

    def add(name: str, amount: str, day: date, **extra: Any) -> None:
        body = {
            "kind": cats[name]["kind"],
            "categoryId": cats[name]["id"],
            "amount": amount,
            "occurredOn": day.isoformat(),
            **extra,
        }
        assert client.post(f"{API}/transactions", json=body, headers=headers).status_code == 201

    add("Product sales", "10000", LAST)
    add("Inventory purchases", "4000", LAST)
    add("Rent", "3000", LAST)
    add(
        "Product sales",
        "2500",
        TODAY - timedelta(days=75),  # always before last month, whatever today is
        paymentStatus="unpaid",
        dueOn=(TODAY - timedelta(days=20)).isoformat(),
    )
    return {"headers": headers}


def ask(client: TestClient, owner: dict[str, Any], question: str) -> dict[str, Any]:
    response = client.post(
        f"{API}/assistant/ask", json={"question": question}, headers=owner["headers"]
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def use_model(app: FastAPI, mode: str) -> None:
    app.dependency_overrides[get_extractor] = lambda: FakeModel(mode)


def fact(answer: dict[str, Any], label: str) -> Decimal:
    return Decimal(next(f["value"] for f in answer["facts"] if f["label"] == label))


# Known-answer questions: (question, intent, expected facts)
EVALS = [
    (
        "How much profit did I make last month?",
        "pnl",
        {"Net revenue": "10000.00", "Cost of sales (COGS)": "4000.00", "Net profit": "3000.00"},
    ),
    ("What were my sales last month?", "pnl", {"Net revenue": "10000.00"}),
    ("Who owes me money?", "overdue", {"Overdue receivables": "2500.00"}),
    ("How much cash came in last month?", "cash", {"Cash in": "10000.00", "Cash out": "7000.00"}),
]


@pytest.mark.parametrize(("question", "intent", "expected"), EVALS)
@pytest.mark.parametrize("mode", ["honest", "liar", "none"])
def test_known_answers(
    app: FastAPI,
    client: TestClient,
    owner: dict[str, Any],
    question: str,
    intent: str,
    expected: dict[str, str],
    mode: str,
) -> None:
    use_model(app, mode)
    answer = ask(client, owner, question)
    assert answer["intent"] == intent
    for label, value in expected.items():
        assert fact(answer, label) == Decimal(value), label
    # Every answer is grounded, sourced and caveated.
    assert answer["facts"] and answer["disclaimer"].startswith(
        "This is information from your own records"
    )
    assert answer["promptVersion"] == PROMPT_VERSION
    expected_source = "ai" if mode == "honest" else "template"  # an invented figure is rejected
    assert answer["source"] == expected_source
    assert "99999" not in answer["answer"]


def test_every_figure_in_an_answer_is_in_the_engine_output(
    app: FastAPI, client: TestClient, owner: dict[str, Any]
) -> None:
    use_model(app, "honest")
    answer = ask(client, owner, "How much profit did I make last month?")
    report = client.get(
        f"{API}/metrics",
        params={"dateFrom": answer["periodFrom"], "dateTo": answer["periodTo"]},
        headers=owner["headers"],
    ).json()
    engine_values = {Decimal(m["value"]) for m in report["metrics"] if m["value"] is not None}
    for item in answer["facts"]:
        assert Decimal(item["value"]) in engine_values, item
        assert item["filters"], item  # evidence: the records behind it
    assert answer["periodFrom"] == LAST.replace(day=1).isoformat()


def test_help_data_gate_feedback_and_tenancy(
    app: FastAPI, client: TestClient, owner: dict[str, Any], make_token: TokenFactory
) -> None:
    use_model(app, "none")
    unknown = ask(client, owner, "Write me a poem")
    assert unknown["intent"] == "help" and unknown["facts"] == []

    other = bearer(make_token(subject="owner-b", email="b@example.com"))
    create_business(client, other["Authorization"].split()[1], name="Beta")
    empty = client.post(
        f"{API}/assistant/ask", json={"question": "How much profit last month?"}, headers=other
    ).json()
    assert (
        empty["facts"] == [] and "haven't recorded any transactions" in empty["answer"]
    )  # data gate, and no data from Alpha

    answer = ask(client, owner, "Who owes me money?")
    assert (
        client.post(
            f"{API}/assistant/insights/{answer['id']}/feedback",
            json={"correct": True},
            headers=owner["headers"],
        ).status_code
        == 204
    )
    assert (
        client.post(
            f"{API}/assistant/insights/{answer['id']}/feedback",
            json={"correct": False},
            headers=other,
        ).status_code
        == 404
    )
    history = client.get(f"{API}/assistant/history", headers=owner["headers"]).json()
    assert history[0]["correct"] is True
    assert client.get(f"{API}/assistant/history", headers=other).json()[0]["facts"] == []


def test_briefing_uses_no_model_and_daily_cap(
    app: FastAPI, client: TestClient, owner: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_model(app, "liar")
    start = LAST.replace(day=1)
    brief = client.get(
        f"{API}/assistant/briefing",
        params={"dateFrom": start.isoformat(), "dateTo": LAST.isoformat()},
        headers=owner["headers"],
    ).json()
    assert brief["source"] == "template" and brief["kind"] == "briefing"
    assert "10,000.00" in brief["answer"]
    monkeypatch.setitem(SETTINGS, "assistant_daily_limit", 1)  # the default, as if unset
    ask(client, owner, "Who owes me money?")
    capped = client.post(
        f"{API}/assistant/ask", json={"question": "Who owes me money?"}, headers=owner["headers"]
    )
    assert (capped.status_code, capped.json()["error"]["code"]) == (409, "ai_limit")
