"""Column mappings and turning one file row into a transaction (or a clear reason why not).

Columns are referred to by header name, so a saved mapping works on next month's file too.
"""

import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from pydantic import Field

from app.modules.categories.models import CategoryKind
from app.modules.transactions.models import PaymentStatus
from app.shared.currencies import currency_decimals
from app.shared.money import fits_currency
from app.shared.schemas import RequestSchema
from app.shared.text import has_forbidden_characters

ColumnName = Annotated[str, Field(min_length=1, max_length=100)]
Values = Annotated[list[Annotated[str, Field(max_length=60)]], Field(max_length=20)]


class Mapping(RequestSchema):
    date_column: ColumnName
    date_format: Literal["auto", "dmy", "mdy", "ymd"] = "auto"
    # signed: one column, minus = cost; debit_credit: two columns; type_column: amount + Dr/Cr
    # column; income_only / expense_only: every row is that kind (e.g. a Shopify orders file).
    amount_mode: Literal["signed", "debit_credit", "type_column", "income_only", "expense_only"]
    amount_column: ColumnName | None = None
    debit_column: ColumnName | None = None
    credit_column: ColumnName | None = None
    type_column: ColumnName | None = None
    income_values: Values = Field(
        default_factory=lambda: ["cr", "credit", "income", "in", "deposit"]
    )
    description_column: ColumnName | None = None
    counterparty_column: ColumnName | None = None
    category_column: ColumnName | None = None
    payment_column: ColumnName | None = None
    unpaid_values: Values = Field(default_factory=list)
    skip_values: Values = Field(
        default_factory=list
    )  # e.g. Shopify "refunded", "voided": not imported
    cost_kind: Literal["expense", "cost_of_sales"] = "expense"
    default_income_category_id: uuid.UUID | None = None
    default_cost_category_id: uuid.UUID | None = None

    def columns(self) -> set[str]:
        names = (
            self.date_column, self.amount_column, self.debit_column, self.credit_column,
            self.type_column, self.description_column, self.counterparty_column,
            self.category_column, self.payment_column,
        )  # fmt: skip
        return {name for name in names if name}


# Header names people's files commonly use, for the first guess at a mapping.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "date": (
        "date",
        "transaction date",
        "txn date",
        "value date",
        "posting date",
        "created at",
        "paid at",
        "tarikh",
    ),
    "amount": ("amount", "total", "value", "net amount", "amount (pkr)", "rakam"),
    "debit": ("debit", "withdrawal", "withdrawals", "paid out", "money out", "dr"),
    "credit": ("credit", "deposit", "deposits", "paid in", "money in", "cr"),
    "type": ("type", "dr/cr", "cr/dr", "debit/credit", "transaction type"),
    "description": (
        "description",
        "narration",
        "details",
        "particulars",
        "memo",
        "remarks",
        "name",
    ),
    "counterparty": (
        "counterparty",
        "payee",
        "customer",
        "vendor",
        "supplier",
        "billing name",
        "party",
    ),
    "category": ("category", "account", "head"),
    "payment": ("financial status", "payment status", "status"),
}

PRESETS: dict[str, dict[str, Any]] = {
    "bank_statement": {
        "label": "Bank statement (Date, Description, Debit, Credit)",
        "mapping": {"amount_mode": "debit_credit", "date_format": "auto"},
    },
    "shopify_orders": {
        "label": "Shopify orders export",
        "mapping": {
            "amount_mode": "income_only",
            "date_column": "Created at",
            "amount_column": "Total",
            "description_column": "Name",
            "counterparty_column": "Billing Name",
            "payment_column": "Financial Status",
            "unpaid_values": ["pending", "authorized", "partially_paid"],
            "skip_values": ["refunded", "voided", "partially_refunded"],
        },
    },
}


def _find(headers: list[str], key: str) -> str | None:
    lowered = {header.lower(): header for header in headers}
    return next((lowered[name] for name in _SYNONYMS[key] if name in lowered), None)


def suggest_mapping(headers: list[str]) -> dict[str, Any]:
    """A first guess from the header names; the user checks it in the mapping step."""
    found = {key: _find(headers, key) for key in _SYNONYMS}
    if {"Created at", "Total", "Financial Status"} <= set(headers):
        return dict(PRESETS["shopify_orders"]["mapping"])
    if found["debit"] and found["credit"]:
        mode = "debit_credit"
    elif found["amount"] and found["type"]:
        mode = "type_column"
    else:
        mode = "signed"
    return {
        "date_column": found["date"],
        "date_format": "auto",
        "amount_mode": mode,
        "amount_column": found["amount"],
        "debit_column": found["debit"],
        "credit_column": found["credit"],
        "type_column": found["type"] if mode == "type_column" else None,
        "description_column": found["description"],
        "counterparty_column": found["counterparty"],
        "category_column": found["category"],
    }


# --- Cell parsing -------------------------------------------------------------------------

_MONTH_FORMATS = (
    "%d %b %Y",
    "%d %B %Y",
    "%d-%b-%Y",
    "%d-%b-%y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%b %d %Y",
)
_NUMERIC_DATE = re.compile(r"(\d{1,4})[/.\-](\d{1,2})[/.\-](\d{1,4})")


def guess_date_order(values: list[str]) -> Literal["dmy", "mdy", "ymd"]:
    """Day-first unless the file proves otherwise (a second part above 12)."""
    for value in values:
        if match := _NUMERIC_DATE.match(value.strip()):
            first, second = int(match[1]), int(match[2])
            if len(match[1]) == 4:
                return "ymd"
            if second > 12 >= first:
                return "mdy"
            if first > 12:
                return "dmy"
    return "dmy"


def parse_date(value: str, order: Literal["dmy", "mdy", "ymd"]) -> date | None:
    text = value.strip()
    if not text:
        return None
    if match := re.match(r"(\d{4})-(\d{2})-(\d{2})", text):  # ISO, also "2026-11-01 10:00:00 +0500"
        order, parts = "ymd", (match[1], match[2], match[3])
    elif match := _NUMERIC_DATE.fullmatch(text.split(" ")[0]):
        parts = (match[1], match[2], match[3])
        if len(parts[0]) == 4:
            order = "ymd"
    else:
        for pattern in _MONTH_FORMATS:
            try:
                return datetime.strptime(text, pattern).date()
            except ValueError:
                continue
        return None
    first, second, third = (int(part) for part in parts)
    year, month, day = {
        "ymd": (first, second, third),
        "dmy": (third, second, first),
        "mdy": (third, first, second),
    }[order]
    if year < 100:
        year += 2000
    try:
        return date(year, month, day)
    except ValueError:
        return None


_CURRENCY_TEXT = re.compile(r"(?i)\b(rs|pkr|inr|usd|aed|sar|gbp|eur)\b\.?|[₨$€£]")


def parse_amount(value: str) -> Decimal | None:
    """Signed exact amount from text like "1,250.50", "(1,200)", "Rs 500 Dr", "-75". None if blank;
    raises ValueError if it isn't a number."""
    text = _CURRENCY_TEXT.sub("", value).replace(",", "").replace(" ", "").strip()
    if not text:
        return None
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative, text = True, text[1:-1]
    lowered = text.lower()
    for suffix, is_negative in (("dr", True), ("cr", False)):
        if lowered.endswith(suffix):
            negative, text = negative or is_negative, text[: -len(suffix)]
            break
    if text.endswith("-"):
        negative, text = True, text[:-1]
    if not re.fullmatch(r"[+-]?\d+(\.\d+)?", text):
        raise ValueError(value)
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise ValueError(value) from None
    return -amount if negative else amount


def clean_text(value: str, limit: int) -> str | None:
    """Imported text, with control/invisible characters removed and the length capped."""
    cleaned = "".join(" " if has_forbidden_characters(char) else char for char in value).strip()
    return " ".join(cleaned.split())[:limit] or None


# --- Rows ---------------------------------------------------------------------------------


@dataclass(slots=True)
class RowResult:
    status: Literal["valid", "rejected", "skipped"]
    parsed: dict[str, Any] | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class CategoryInfo:
    id: uuid.UUID
    name: str
    kind: CategoryKind
    active: bool


def convert_row(
    cells: dict[str, str],
    mapping: Mapping,
    *,
    date_order: Literal["dmy", "mdy", "ymd"],
    currency: str,
    categories: list[CategoryInfo],
    earliest: date,
    latest: date,
) -> RowResult:
    def cell(column: str | None) -> str:
        return cells.get(column, "") if column else ""

    payment_value = cell(mapping.payment_column).strip().lower()
    if payment_value and payment_value in {v.lower() for v in mapping.skip_values}:
        return RowResult("skipped", error=f"Skipped ({payment_value})")

    try:
        if mapping.amount_mode == "debit_credit":
            debit, credit = (
                parse_amount(cell(mapping.debit_column)),
                parse_amount(cell(mapping.credit_column)),
            )
            if debit and credit:
                return RowResult("rejected", error="Both debit and credit are filled in")
            signed = abs(credit) if credit else (-abs(debit) if debit else None)
        else:
            signed = parse_amount(cell(mapping.amount_column))
    except ValueError as error:
        return RowResult("rejected", error=f'"{str(error)[:40]}" is not an amount')
    if signed is None or signed == 0:
        return RowResult("skipped", error="No amount")

    if mapping.amount_mode == "income_only":
        is_income = True
    elif mapping.amount_mode == "expense_only":
        is_income = False
    elif mapping.amount_mode == "type_column":
        type_value = cell(mapping.type_column).strip().lower()
        if not type_value:
            return RowResult("rejected", error="The type column is empty")
        is_income = type_value in {v.lower() for v in mapping.income_values}
    else:
        is_income = signed > 0
    kind = CategoryKind.INCOME if is_income else CategoryKind(mapping.cost_kind)
    amount = abs(signed)
    if not fits_currency(amount, currency):
        places = currency_decimals(currency)
        return RowResult(
            "rejected", error=f"{currency} amounts can have at most {places} decimal places"
        )

    raw_date = cell(mapping.date_column)
    day = parse_date(raw_date, date_order if mapping.date_format == "auto" else mapping.date_format)
    if day is None:
        return RowResult(
            "rejected", error=f'"{raw_date[:30]}" is not a date' if raw_date else "No date"
        )
    if not earliest <= day <= latest:
        return RowResult("rejected", error="The date is too far in the past or future")

    category = _category(cell(mapping.category_column), kind, mapping, categories)
    if category is None:
        return RowResult(
            "rejected", error="No matching category; choose a default category for this kind"
        )

    paid = (
        PaymentStatus.UNPAID
        if payment_value and payment_value in {v.lower() for v in mapping.unpaid_values}
        else PaymentStatus.PAID
    )
    return RowResult(
        "valid",
        parsed={
            "kind": category.kind.value,  # a cost row takes its category's kind
            "occurred_on": day.isoformat(),
            "amount": str(amount),
            "category_id": str(category.id),
            "category_name": category.name,
            "description": clean_text(cell(mapping.description_column), 500),
            "counterparty": clean_text(cell(mapping.counterparty_column), 160),
            "payment_status": paid.value,
        },
    )


def _category(
    name: str, kind: CategoryKind, mapping: Mapping, categories: list[CategoryInfo]
) -> CategoryInfo | None:
    """Income rows take income categories; cost rows take either cost kind (a "Packaging" column
    value finds the cost-of-sales category even if the mapping's default cost kind is expense)."""
    allowed = (
        {CategoryKind.INCOME}
        if kind is CategoryKind.INCOME
        else {CategoryKind.COST_OF_SALES, CategoryKind.EXPENSE}
    )
    usable = [c for c in categories if c.active and c.kind in allowed]
    wanted = name.strip().lower()
    if wanted and (match := next((c for c in usable if c.name.lower() == wanted), None)):
        return match
    default_id = (
        mapping.default_income_category_id
        if kind is CategoryKind.INCOME
        else mapping.default_cost_category_id
    )
    return next((c for c in usable if c.id == default_id), None)


def duplicate_key(parsed: dict[str, Any]) -> tuple[str, str, str, str]:
    """Rows match on date, amount, counterparty and description (ignoring case and spacing)."""

    def norm(value: object) -> str:
        return " ".join(str(value or "").lower().split())

    return (
        parsed["occurred_on"],
        str(Decimal(parsed["amount"]).normalize()),
        norm(parsed.get("counterparty")),
        norm(parsed.get("description")),
    )
