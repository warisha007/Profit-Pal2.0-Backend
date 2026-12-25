"""Helpers for per-business lists (categories, products, tax rates, ...).

Every lookup is scoped to the caller's business, so an ID from another business behaves exactly
like an unknown ID (404). Names are unique among active items; items are archived, not deleted.
Each list holds at most MAX_ITEMS_PER_LIST items (archived included), so one account cannot fill
the database.
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from psycopg import errors as pg_errors
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError
from app.infrastructure.database.base import BusinessListItem, BusinessRow
from app.shared.schemas import PageParams

MAX_ITEMS_PER_LIST = 1000


def list_items[T: BusinessListItem](
    session: Session,
    model: type[T],
    business_id: uuid.UUID,
    *,
    include_archived: bool,
    page: PageParams,
    filters: Sequence[ColumnElement[bool]] = (),
) -> tuple[list[T], int]:
    conditions = [model.business_id == business_id, *filters]
    if not include_archived:
        conditions.append(model.archived_at.is_(None))
    total = session.scalar(select(func.count()).select_from(model).where(*conditions)) or 0
    items = session.scalars(
        select(model)
        .where(*conditions)
        .order_by(model.name_key, model.id)
        .limit(page.limit)
        .offset(page.offset)
    ).all()
    return list(items), total


def get_item[T: BusinessRow](
    session: Session, model: type[T], business_id: uuid.UUID, item_id: uuid.UUID, label: str
) -> T:
    item = session.scalar(
        select(model).where(model.id == item_id, model.business_id == business_id)
    )
    if item is None:
        raise NotFoundError(f"{label.capitalize()} not found.")
    return item


def set_archived(item: BusinessListItem, archived: bool | None) -> None:
    if archived is None:
        return
    if not archived:
        item.archived_at = None
    elif item.archived_at is None:
        item.archived_at = datetime.now(UTC)


def commit_unique(session: Session, label: str) -> None:
    """Commits; a clash with an active item's name becomes 409 `name_taken`."""
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        diag = getattr(exc.orig, "diag", None)
        constraint = getattr(diag, "constraint_name", None) or ""
        if isinstance(exc.orig, pg_errors.UniqueViolation) and constraint.endswith("_active_name"):
            raise ConflictError(
                f"An active {label} with this name already exists.", code="name_taken"
            ) from None
        raise


def add_item(session: Session, item: BusinessListItem, label: str) -> None:
    """Adds a new list item: 409 `list_full` at the cap, 409 `name_taken` for a duplicate name."""
    model = type(item)
    count = session.scalar(
        select(func.count()).select_from(model).where(model.business_id == item.business_id)
    )
    if (count or 0) >= MAX_ITEMS_PER_LIST:
        raise ConflictError(
            f"This list is full ({MAX_ITEMS_PER_LIST} {label} entries). Reuse an archived one.",
            code="list_full",
        )
    session.add(item)
    commit_unique(session, label)
