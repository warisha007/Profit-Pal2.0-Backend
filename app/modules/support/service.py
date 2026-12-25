"""Ticket rules shared by the customer and staff sides."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError, RateLimitedError
from app.modules.businesses.models import Business
from app.modules.support.models import (
    Ticket,
    TicketCategory,
    TicketMessage,
    TicketPriority,
    TicketStatus,
)
from app.modules.users.models import User

MAX_OPEN_TICKETS = 10  # per customer, against flooding
MAX_TICKETS_PER_DAY = 20
OPEN_STATES = (TicketStatus.OPEN, TicketStatus.IN_PROGRESS, TicketStatus.WAITING_ON_CUSTOMER)

# A sensible starting priority; staff can change it.
_DEFAULT_PRIORITY = {
    TicketCategory.PROBLEM: TicketPriority.HIGH,
    TicketCategory.BILLING: TicketPriority.HIGH,
    TicketCategory.COMPLAINT: TicketPriority.HIGH,
}


def open_ticket(
    session: Session, user: User, category: TicketCategory, subject: str, body: str
) -> Ticket:
    open_count = session.scalar(
        select(func.count()).where(Ticket.requester_id == user.id, Ticket.status.in_(OPEN_STATES))
    )
    today_count = session.scalar(
        select(func.count()).where(
            Ticket.requester_id == user.id,
            Ticket.created_at >= datetime.now(UTC) - timedelta(days=1),
        )
    )
    if (open_count or 0) >= MAX_OPEN_TICKETS or (today_count or 0) >= MAX_TICKETS_PER_DAY:
        raise RateLimitedError(
            "You have many open requests. Please wait for a reply before sending more."
        )
    business_id = session.scalar(select(Business.id).where(Business.owner_user_id == user.id))
    ticket = Ticket(
        requester_id=user.id,
        business_id=business_id,
        category=category,
        subject=subject,
        status=TicketStatus.OPEN,
        priority=_DEFAULT_PRIORITY.get(category, TicketPriority.NORMAL),
        unread_by_staff=True,
        unread_by_customer=False,
    )
    session.add(ticket)
    session.flush()
    session.add(TicketMessage(ticket_id=ticket.id, author_id=user.id, from_staff=False, body=body))
    session.commit()
    return ticket


def own_ticket(session: Session, user: User, ticket_id: uuid.UUID) -> Ticket:
    """A customer's own ticket; anyone else's looks like it doesn't exist."""
    ticket = session.get(Ticket, ticket_id)
    if ticket is None or ticket.requester_id != user.id:
        raise NotFoundError("Request not found.")
    return ticket


def customer_reply(session: Session, user: User, ticket: Ticket, body: str) -> None:
    if ticket.status is TicketStatus.CLOSED:
        raise ConflictError("This request is closed. Please open a new one.", code="ticket_closed")
    session.add(TicketMessage(ticket_id=ticket.id, author_id=user.id, from_staff=False, body=body))
    # A reply reopens a resolved request and puts it back in the staff queue.
    if ticket.status in {TicketStatus.WAITING_ON_CUSTOMER, TicketStatus.RESOLVED}:
        ticket.status, ticket.resolved_at = TicketStatus.OPEN, None
    ticket.unread_by_staff = True
    ticket.updated_at = datetime.now(UTC)
    session.commit()


def staff_reply(
    session: Session, staff: User, ticket: Ticket, body: str, *, internal: bool
) -> None:
    session.add(
        TicketMessage(
            ticket_id=ticket.id, author_id=staff.id, from_staff=True, internal=internal, body=body
        )
    )
    if not internal:
        ticket.unread_by_customer = True
        if ticket.status in {TicketStatus.OPEN, TicketStatus.IN_PROGRESS}:
            ticket.status = TicketStatus.WAITING_ON_CUSTOMER
        if ticket.assignee_id is None:
            ticket.assignee_id = staff.id  # whoever answers first takes it
    ticket.updated_at = datetime.now(UTC)
    session.commit()


def set_status(ticket: Ticket, status: TicketStatus) -> None:
    ticket.status = status
    resolved = status in {TicketStatus.RESOLVED, TicketStatus.CLOSED}
    if resolved and ticket.resolved_at is None:
        ticket.resolved_at = datetime.now(UTC)
    elif not resolved:
        ticket.resolved_at = None
