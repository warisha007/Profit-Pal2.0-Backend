"""Writing and reading audit events. Events are added to the caller's database transaction, so a
change and its audit record are committed (or rolled back) together."""

import uuid
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.audit.models import AuditEvent
from app.modules.users.models import User
from app.shared.money import format_amount


def json_value(value: object) -> Any:
    """Audit-safe JSON: exact decimals and dates as strings."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    return value


MONEY_FIELDS = frozenset({"amount", "amount_paid"})


def snapshot(entity: object, fields: Iterable[str]) -> dict[str, Any]:
    """Field values as JSON. Money is shown with its currency's decimals (PKR 1500.50, not
    1500.500), so a stored value and a newly entered one compare equal."""
    currency = getattr(entity, "currency", None)
    values: dict[str, Any] = {}
    for field in fields:
        value = getattr(entity, field)
        if field in MONEY_FIELDS and isinstance(value, Decimal) and currency:
            values[field] = format_amount(value, currency)
        elif field == "quantity" and isinstance(value, Decimal):
            values[field] = f"{value.normalize():f}"
        else:
            values[field] = json_value(value)
    return values


def changes(before: dict[str, Any], after: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    changed = [key for key in after if before.get(key) != after[key]]
    return {key: before.get(key) for key in changed}, {key: after[key] for key in changed}


def record(
    session: Session,
    *,
    business_id: uuid.UUID,
    entity_type: str,
    entity_id: uuid.UUID,
    action: str,
    actor_id: uuid.UUID | None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    session.add(
        AuditEvent(
            business_id=business_id,
            entity_type=entity_type,
            entity_id=entity_id,
            action=action,
            actor_id=actor_id,
            before=before,
            after=after,
        )
    )


def history(
    session: Session, business_id: uuid.UUID, entity_type: str, entity_id: uuid.UUID
) -> list[tuple[AuditEvent, User | None]]:
    rows = session.execute(
        select(AuditEvent, User)
        .outerjoin(User, User.id == AuditEvent.actor_id)
        .where(
            AuditEvent.business_id == business_id,
            AuditEvent.entity_type == entity_type,
            AuditEvent.entity_id == entity_id,
        )
        .order_by(AuditEvent.created_at.desc(), AuditEvent.id)
    )
    return [(event, user) for event, user in rows]
