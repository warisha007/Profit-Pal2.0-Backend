import uuid
from datetime import date
from typing import Annotated

from pydantic import AfterValidator, Field

from app.modules.categories.models import CategoryKind
from app.modules.transactions.models import PaymentStatus
from app.shared.schemas import ApiSchema, RequestSchema
from app.shared.text import has_forbidden_characters


def _note_text(value: str) -> str:
    # Notes may span lines; other control or invisible characters are refused.
    if has_forbidden_characters(value.replace("\n", " ").replace("\t", " ")):
        raise ValueError("must not contain control or invisible characters")
    return value


class ParseRequest(RequestSchema):
    text: Annotated[str, Field(min_length=1, max_length=2000), AfterValidator(_note_text)]


class AmountOption(ApiSchema):
    label: str
    amount: str


class DraftQuestion(ApiSchema):
    field: str
    message: str
    options: list[AmountOption]


class DraftEntry(ApiSchema):
    """A proposed transaction. Nothing is saved until the user confirms it."""

    kind: CategoryKind
    amount: str
    quantity: str | None
    category_id: uuid.UUID
    category_name: str
    product_id: uuid.UUID | None
    product_name: str | None
    service_id: uuid.UUID | None
    client_id: uuid.UUID | None
    occurred_on: date
    description: str
    counterparty: str | None
    payment_status: PaymentStatus
    source_text: str  # the words this entry came from
    parsed_by: str  # "rules" or "ai"
    question: DraftQuestion | None
    notes: list[str]


class ParseResponse(ApiSchema):
    entries: list[DraftEntry]
    unparsed: list[str]  # parts that couldn't be read; the user can add them by hand
    used_ai: bool
    ai_available: bool
    notes: list[str]
