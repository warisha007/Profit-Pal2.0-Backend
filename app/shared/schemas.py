"""Shared API schema conventions.

- JSON fields are camelCase on the wire, snake_case in Python.
- Request bodies reject unknown fields, which blocks mass-assignment of fields a client
  should not control (e.g. ownership or role).
- Collection endpoints return `Page[T]` and accept `limit`/`offset`.
"""

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.shared.text import PrintableText

DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 200


class ApiSchema(BaseModel):
    """Base for response schemas."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, from_attributes=True)


class RequestSchema(ApiSchema):
    """Base for request bodies: unknown fields are rejected, strings are trimmed."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ErrorDetail(ApiSchema):
    field: str | None = None
    message: str
    type: str | None = None


class ErrorBody(ApiSchema):
    code: str
    message: str
    details: list[ErrorDetail] | None = None
    request_id: str | None = None


class ErrorResponse(ApiSchema):
    error: ErrorBody


class PageParams(BaseModel):
    limit: int = Field(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT)
    offset: int = Field(default=0, ge=0)


class Page[T](ApiSchema):
    items: list[T]
    total: int
    limit: int
    offset: int


# Name of an item in a per-business list (category, product, client, ...).
ItemName = Annotated[PrintableText, Field(min_length=1, max_length=120)]


class ListItemResponse(ApiSchema):
    id: uuid.UUID
    name: str
    archived_at: datetime | None
    created_at: datetime
