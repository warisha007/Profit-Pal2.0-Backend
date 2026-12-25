"""Recurring templates create draft transactions on schedule.

There is no background scheduler: whenever the business uses the transactions API, due drafts
are created ("catch-up"). Template rows are locked while they are processed and a unique index
allows one transaction per template and date, so concurrent requests never create duplicates.
"""

import calendar
import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, UnprocessableError
from app.modules.audit import service as audit
from app.modules.businesses.models import Business
from app.modules.businesses.service import require_profile
from app.modules.transactions.models import (
    Frequency,
    PaymentStatus,
    RecurringTemplate,
    Transaction,
    TransactionSource,
    TransactionStatus,
)
from app.modules.transactions.schemas import CreateTemplateRequest, UpdateTemplateRequest
from app.modules.transactions.service import (
    AUDITED_FIELDS,
    ENTITY,
    LINKS,
    Entry,
    business_today,
    validate_entry,
)
from app.modules.users.models import User

TEMPLATE_ENTITY = "recurring_template"
TEMPLATE_FIELDS = (
    "name",
    "category_id",
    "amount",
    "description",
    "counterparty",
    "payment_status",
    "end_on",
    "active",
    "archived_at",
)
# A long-unused template creates at most this many drafts per catch-up.
MAX_DRAFTS_PER_RUN = 24
# Each template can create drafts on every catch-up, so their number is capped.
MAX_TEMPLATES = 200
_MONTHS = {Frequency.MONTHLY: 1, Frequency.QUARTERLY: 3, Frequency.YEARLY: 12}


def occurrence(start_on: date, frequency: Frequency, index: int) -> date:
    """The `index`-th date of a schedule. Months keep the start day, clamped to short months
    (Jan 31 -> Feb 28 -> Mar 31), so dates never drift."""
    if frequency is Frequency.WEEKLY:
        return start_on + timedelta(weeks=index)
    months = start_on.month - 1 + _MONTHS[frequency] * index
    year, month = start_on.year + months // 12, months % 12 + 1
    return date(year, month, min(start_on.day, calendar.monthrange(year, month)[1]))


def next_after(template: RecurringTemplate, current: date) -> date:
    index = 0
    while (day := occurrence(template.start_on, template.frequency, index)) <= current:
        index += 1
    return day


def catch_up(session: Session, business: Business) -> int:
    """Creates the drafts that are due today or earlier. Returns how many were created."""
    today = business_today(business)
    templates = session.scalars(
        select(RecurringTemplate)
        .where(
            RecurringTemplate.business_id == business.id,
            RecurringTemplate.active.is_(True),
            RecurringTemplate.archived_at.is_(None),
            RecurringTemplate.next_on <= today,
        )
        .with_for_update(skip_locked=True)
    ).all()
    created = 0
    for template in templates:
        for _ in range(MAX_DRAFTS_PER_RUN):
            day = template.next_on
            if day > today or (template.end_on is not None and day > template.end_on):
                break
            created += _insert_draft(session, business, template, day)
            template.next_on = next_after(template, day)
    if templates:
        session.commit()
    return created


def _insert_draft(
    session: Session, business: Business, template: RecurringTemplate, day: date
) -> int:
    values = {
        "id": uuid.uuid4(),
        "business_id": business.id,
        "kind": template.kind,
        "category_id": template.category_id,
        "amount": template.amount,
        "currency": require_profile(business).base_currency,
        "description": template.description or template.name,
        "counterparty": template.counterparty,
        "occurred_on": day,
        "payment_status": template.payment_status,
        "status": TransactionStatus.DRAFT,
        "source": TransactionSource.RECURRING,
        "recurring_template_id": template.id,
        "created_by": template.created_by,
        "updated_by": template.created_by,
        **{field: getattr(template, field) for field in LINKS},
    }
    inserted = session.scalar(
        insert(Transaction)
        .values(values)
        .on_conflict_do_nothing(
            index_elements=["recurring_template_id", "occurred_on"],
            index_where=Transaction.recurring_template_id.is_not(None),
        )
        .returning(Transaction.id)
    )
    if inserted is None:
        return 0
    draft = session.get_one(Transaction, inserted)
    audit.record(
        session,
        business_id=business.id,
        entity_type=ENTITY,
        entity_id=inserted,
        action="generated",
        actor_id=None,
        after=audit.snapshot(draft, AUDITED_FIELDS),
    )
    return 1


def _invalid(field: str, message: str) -> UnprocessableError:
    return UnprocessableError(
        message, details=[{"field": field, "message": message, "type": "invalid"}]
    )


def create_template(
    session: Session, business: Business, actor: User, body: CreateTemplateRequest
) -> RecurringTemplate:
    count = session.scalar(select(func.count()).where(RecurringTemplate.business_id == business.id))
    if (count or 0) >= MAX_TEMPLATES:
        raise ConflictError(
            f"You can have at most {MAX_TEMPLATES} recurring entries.", code="list_full"
        )
    if body.payment_status is PaymentStatus.PARTIAL:
        raise _invalid("paymentStatus", "A recurring entry is either paid or unpaid.")
    if body.end_on is not None and body.end_on < body.start_on:
        raise _invalid("endOn", "The end date must be on or after the start date.")
    links = {field: getattr(body, field) for field in LINKS}
    entry = Entry(body.kind, body.category_id, body.amount, body.payment_status, None, links)
    validate_entry(session, business, entry, category_changed=True)

    template = RecurringTemplate(
        id=uuid.uuid4(),
        business_id=business.id,
        name=body.name,
        kind=body.kind,
        category_id=body.category_id,
        amount=body.amount,
        currency=require_profile(business).base_currency,
        description=body.description,
        counterparty=body.counterparty,
        payment_status=body.payment_status,
        frequency=body.frequency,
        start_on=body.start_on,
        next_on=body.start_on,
        end_on=body.end_on,
        created_by=actor.id,
        updated_by=actor.id,
        **links,
    )
    session.add(template)
    session.flush()
    audit.record(
        session,
        business_id=business.id,
        entity_type=TEMPLATE_ENTITY,
        entity_id=template.id,
        action="created",
        actor_id=actor.id,
        after=audit.snapshot(template, TEMPLATE_FIELDS),
    )
    return template


def update_template(
    session: Session,
    business: Business,
    actor: User,
    template: RecurringTemplate,
    body: UpdateTemplateRequest,
) -> None:
    before = audit.snapshot(template, TEMPLATE_FIELDS)
    sent = body.model_fields_set
    for field in ("name", "category_id", "amount", "payment_status", "active"):
        if (value := getattr(body, field)) is not None:
            setattr(template, field, value)
    for field in ("description", "counterparty", "end_on"):
        if field in sent:
            setattr(template, field, getattr(body, field))
    if body.archived is not None:
        template.archived_at = (
            (template.archived_at or datetime.now(UTC)) if body.archived else None
        )
    if template.payment_status is PaymentStatus.PARTIAL:
        raise _invalid("paymentStatus", "A recurring entry is either paid or unpaid.")
    if template.end_on is not None and template.end_on < template.start_on:
        raise _invalid("endOn", "The end date must be on or after the start date.")
    links = {field: getattr(template, field) for field in LINKS}
    entry = Entry(
        template.kind, template.category_id, template.amount, template.payment_status, None, links
    )
    validate_entry(
        session,
        business,
        entry,
        category_changed=before["category_id"] != str(template.category_id),
    )

    old, new = audit.changes(before, audit.snapshot(template, TEMPLATE_FIELDS))
    if new:
        template.updated_by = actor.id
        audit.record(
            session,
            business_id=business.id,
            entity_type=TEMPLATE_ENTITY,
            entity_id=template.id,
            action="updated",
            actor_id=actor.id,
            before=old,
            after=new,
        )
