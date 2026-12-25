import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.modules.categories.models import CategoryKind as K
from app.modules.quick_entry.parser import (
    CategoryRef,
    Context,
    Named,
    amounts_mentioned,
    parse,
    split_clauses,
)
from app.modules.transactions.models import Frequency, PaymentStatus
from app.modules.transactions.recurring import occurrence

TODAY = date(2026, 11, 29)
CATEGORIES = [
    CategoryRef(uuid.uuid4(), name, kind)
    for name, kind in [
        ("Product sales", K.INCOME),
        ("Other income", K.INCOME),
        ("Inventory purchases", K.COST_OF_SALES),
        ("Packaging", K.COST_OF_SALES),
        ("Shipping & delivery", K.COST_OF_SALES),
        ("Rent", K.EXPENSE),
        ("Utilities", K.EXPENSE),
        ("Other expenses", K.EXPENSE),
    ]
]
XYZ = Named(uuid.uuid4(), "xyz")
CANDLE = Named(uuid.uuid4(), "Soy candle")
ACME = Named(uuid.uuid4(), "Acme Ltd")
CONTEXT = Context(TODAY, CATEGORIES, products=[XYZ, CANDLE], clients=[ACME])


def summary(text: str) -> list[tuple[str, str, str]]:
    return [(d.kind.value, f"{d.amount:f}", d.category.name) for d in parse(text, CONTEXT).drafts]


def test_the_example_from_the_brief() -> None:
    result = parse(
        "today i delivered 5 orders of xyz amount 123, raw material cost 123 and shipping was 123",
        CONTEXT,
    )
    sale, material, shipping = result.drafts
    assert (sale.kind, sale.amount, sale.quantity, sale.product) == (
        K.INCOME,
        Decimal(123),
        Decimal(5),
        XYZ,
    )
    assert sale.question is not None  # total or each? never guessed silently
    assert [option[1] for option in sale.question.options] == [Decimal(123), Decimal(615)]
    assert (material.kind, material.category.name) == (K.COST_OF_SALES, "Inventory purchases")
    assert (shipping.kind, shipping.category.name) == (K.COST_OF_SALES, "Shipping & delivery")
    assert {d.occurred_on for d in result.drafts} == {TODAY}
    assert result.unparsed == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "yesterday sold 3 soy candles for rs. 1,500 each, packing 200",
            [("income", "4500", "Product sales"), ("cost_of_sales", "200", "Packaging")],
        ),
        (
            "rent 50k paid, bijli ka bill 12,500 rs",
            [("expense", "50000", "Rent"), ("expense", "12500", "Utilities")],
        ),
        ("kal 10 xyz becha 450 per piece", [("income", "4500", "Product sales")]),
        ("rent 5000 for 2 months", [("expense", "5000", "Rent")]),
        ("Acme Ltd paid invoice 2 lakh", [("income", "200000", "Product sales")]),
    ],
)
def test_reads_common_notes(text: str, expected: list[tuple[str, str, str]]) -> None:
    assert summary(text) == expected


def test_dates_and_unpaid() -> None:
    drafts = parse("kal courier 300 udhaar, 25 nov rent 5000", CONTEXT).drafts
    assert (drafts[0].occurred_on, drafts[0].payment_status) == (
        date(2026, 11, 28),
        PaymentStatus.UNPAID,
    )
    assert drafts[1].occurred_on == date(2026, 11, 25)
    # A day said once carries on to the next parts of the same note.
    later = parse("yesterday sold xyz for 500, packaging 50", CONTEXT).drafts
    assert {d.occurred_on for d in later} == {date(2026, 11, 28)}


def test_unclear_parts_are_returned_not_guessed() -> None:
    # Two amounts written as money: which one was paid is unclear, so it is not guessed.
    # The part without a number stays with it as context.
    result = parse("bought stuff, paid rs 500 out of rs 1000 for ads", CONTEXT)
    assert result.drafts == []
    assert result.unparsed == ["bought stuff paid rs 500 out of rs 1000 for ads"]
    # A note with no amount at all is returned whole.
    assert parse("bought stuff", CONTEXT).unparsed == ["bought stuff"]


def test_category_guess_is_flagged() -> None:
    (draft,) = parse("spent 900 on misc things", CONTEXT).drafts
    assert draft.category.name == "Other expenses"
    assert "guessed" in draft.notes[0]


def test_numbers_and_clauses() -> None:
    assert amounts_mentioned("5 orders for Rs 1,250.50 and 2k") == {
        Decimal(5),
        Decimal("1250.5"),
        Decimal(2000),
    }
    assert split_clauses("rent 500. bills 200; ads 50 and fuel 20, misc") == [
        "rent 500",
        "bills 200",
        "ads 50",
        "fuel 20 misc",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "we boosted the insta post, it cost eight hundred i.e. 800.",
            [("expense", "800", "Other expenses")],
        ),
        ("aj hum ne 3000rs office rent ke deye", [("expense", "3000", "Rent")]),
        ("aj mujhe 7 orders mile 12000 rs ke", [("income", "12000", "Product sales")]),
    ],
)
def test_amounts_glued_to_rs_and_context_from_earlier_words(
    text: str, expected: list[tuple[str, str, str]]
) -> None:
    assert summary(text) == expected


@pytest.mark.parametrize(
    ("start", "frequency", "index", "expected"),
    [
        (date(2026, 1, 31), Frequency.MONTHLY, 1, date(2026, 2, 28)),
        (date(2026, 1, 31), Frequency.MONTHLY, 2, date(2026, 3, 31)),  # no drift after February
        (date(2024, 2, 29), Frequency.YEARLY, 1, date(2025, 2, 28)),
        (date(2026, 11, 30), Frequency.QUARTERLY, 1, date(2027, 2, 28)),
        (date(2026, 11, 29), Frequency.WEEKLY, 2, date(2026, 12, 13)),
    ],
)
def test_recurring_dates_keep_their_day(
    start: date, frequency: Frequency, index: int, expected: date
) -> None:
    assert occurrence(start, frequency, index) == expected
