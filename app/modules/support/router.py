"""Support requests: customers open and follow their own (/support); staff work the queue and
keep notes about customers (/admin/tickets, /admin/users/{id}/notes)."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status
from pydantic import Field
from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.orm import aliased

from app.api.dependencies import CurrentUser, DbSession, require_permission
from app.core.exceptions import NotFoundError, PermissionDeniedError, UnprocessableError
from app.modules.access.permissions import Permission
from app.modules.access.service import AccessContext
from app.modules.businesses.models import Business
from app.modules.platform.guard import admin_guard
from app.modules.platform.service import audit
from app.modules.support import service
from app.modules.support.models import (
    CustomerNote,
    Ticket,
    TicketCategory,
    TicketMessage,
    TicketPriority,
    TicketStatus,
)
from app.modules.users.models import PlatformRole, User
from app.shared.schemas import RequestSchema
from app.shared.text import MultilineText, PrintableText

router = APIRouter(prefix="/support", tags=["support"])
admin_router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(admin_guard)])

View = Annotated[AccessContext, require_permission(Permission.PLATFORM_VIEW)]
Handle = Annotated[AccessContext, require_permission(Permission.SUPPORT_SESSION)]
Body = Annotated[MultilineText, Field(min_length=2, max_length=5000)]


def _message(m: TicketMessage, author: str | None) -> dict[str, Any]:
    return {
        "id": str(m.id),
        "fromStaff": m.from_staff,
        "internal": m.internal,
        "author": author,
        "body": m.body,
        "at": m.created_at.isoformat(),
    }


def _ticket(t: Ticket, **extra: Any) -> dict[str, Any]:
    return {
        "id": str(t.id),
        "number": t.number,
        "category": t.category.value,
        "subject": t.subject,
        "status": t.status.value,
        "priority": t.priority.value,
        "createdAt": t.created_at.isoformat(),
        "updatedAt": t.updated_at.isoformat(),
        "resolvedAt": t.resolved_at.isoformat() if t.resolved_at else None,
        **extra,
    }


# --- Customers ----------------------------------------------------------------------------


class NewTicket(RequestSchema):
    category: TicketCategory
    subject: Annotated[PrintableText, Field(min_length=3, max_length=200)]
    body: Body


class Reply(RequestSchema):
    body: Body


@router.post("/tickets", status_code=status.HTTP_201_CREATED, summary="Ask for help")
def open_ticket(body: NewTicket, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    ticket = service.open_ticket(session, user, body.category, body.subject, body.body)
    return _ticket(ticket, unread=False)


@router.get("/tickets", summary="My support requests")
def my_tickets(user: CurrentUser, session: DbSession) -> list[dict[str, Any]]:
    tickets = session.scalars(
        select(Ticket).where(Ticket.requester_id == user.id).order_by(Ticket.updated_at.desc())
    )
    return [_ticket(t, unread=t.unread_by_customer) for t in tickets]


@router.get("/tickets/{ticket_id}", summary="One of my requests, with replies")
def my_ticket(ticket_id: uuid.UUID, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    ticket = service.own_ticket(session, user, ticket_id)
    messages = session.scalars(
        select(TicketMessage)
        .where(TicketMessage.ticket_id == ticket.id, TicketMessage.internal.is_(False))
        .order_by(TicketMessage.created_at)
    ).all()
    if ticket.unread_by_customer:
        ticket.unread_by_customer = False
        session.commit()
    # Customers see "ProfitPal support", not which staff member answered.
    return _ticket(
        ticket,
        unread=False,
        messages=[_message(m, "ProfitPal support" if m.from_staff else "You") for m in messages],
    )


@router.post(
    "/tickets/{ticket_id}/messages",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Reply to one of my requests",
)
def reply(ticket_id: uuid.UUID, body: Reply, user: CurrentUser, session: DbSession) -> None:
    service.customer_reply(session, user, service.own_ticket(session, user, ticket_id), body.body)


@router.post(
    "/tickets/{ticket_id}/resolve",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Mark my request as solved",
)
def resolve_own(ticket_id: uuid.UUID, user: CurrentUser, session: DbSession) -> None:
    ticket = service.own_ticket(session, user, ticket_id)
    if ticket.status not in {TicketStatus.RESOLVED, TicketStatus.CLOSED}:
        service.set_status(ticket, TicketStatus.RESOLVED)
        session.commit()


# --- Staff --------------------------------------------------------------------------------


@admin_router.get("/tickets/summary", summary="Ticket queue counts")
def summary(access: View, session: DbSession) -> dict[str, Any]:
    by_status = dict(
        session.execute(select(Ticket.status, func.count()).group_by(Ticket.status)).tuples().all()
    )
    open_filter = Ticket.status.in_(service.OPEN_STATES)
    by_category = dict(
        session.execute(
            select(Ticket.category, func.count()).where(open_filter).group_by(Ticket.category)
        )
        .tuples()
        .all()
    )

    def count(*where: ColumnElement[bool]) -> int:
        return session.scalar(select(func.count()).where(*where)) or 0

    return {
        "byStatus": {k.value: v for k, v in by_status.items()},
        "openByCategory": {k.value: v for k, v in by_category.items()},
        "unassigned": count(open_filter, Ticket.assignee_id.is_(None)),
        "urgent": count(open_filter, Ticket.priority == TicketPriority.URGENT),
        "mine": count(open_filter, Ticket.assignee_id == access.user.id),
        "unread": count(Ticket.unread_by_staff.is_(True)),
    }


@admin_router.get("/tickets", summary="The support queue")
def list_tickets(
    access: View,
    session: DbSession,
    status_filter: Annotated[str | None, Query(alias="status")] = None,  # a status, or "open"
    priority: TicketPriority | None = None,
    category: TicketCategory | None = None,
    assignee: Annotated[str | None, Query(max_length=40)] = None,  # "me", "none" or a user id
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> list[dict[str, Any]]:
    requester, assigned = aliased(User), aliased(User)
    query = (
        select(Ticket, requester.email, Business.name, assigned.email)
        .join(requester, requester.id == Ticket.requester_id)
        .outerjoin(Business, Business.id == Ticket.business_id)
        .outerjoin(assigned, assigned.id == Ticket.assignee_id)
    )
    if status_filter == "open":
        query = query.where(Ticket.status.in_(service.OPEN_STATES))
    elif status_filter:
        try:
            query = query.where(Ticket.status == TicketStatus(status_filter))
        except ValueError:
            raise UnprocessableError("Unknown status.") from None
    if priority:
        query = query.where(Ticket.priority == priority)
    if category:
        query = query.where(Ticket.category == category)
    if assignee == "me":
        query = query.where(Ticket.assignee_id == access.user.id)
    elif assignee == "none":
        query = query.where(Ticket.assignee_id.is_(None))
    elif assignee:
        try:
            query = query.where(Ticket.assignee_id == uuid.UUID(assignee))
        except ValueError:
            raise UnprocessableError("Unknown assignee.") from None
    if q:
        pattern = f"%{q.strip().replace('%', '').replace('_', '')}%"
        number = int(q.strip().lstrip("#")) if q.strip().lstrip("#").isdigit() else None
        query = query.where(
            or_(
                Ticket.subject.ilike(pattern),
                requester.email.ilike(pattern),
                Business.name.ilike(pattern),
                *([Ticket.number == number] if number is not None else []),
            )
        )
    # Most urgent first, then the ones waiting longest for staff.
    rank = {p: i for i, p in enumerate(reversed(list(TicketPriority)))}
    rows = list(
        session.execute(query.order_by(Ticket.updated_at.desc()).limit(limit)).tuples().all()
    )
    rows.sort(key=lambda r: (r[0].status not in service.OPEN_STATES, rank[r[0].priority]))
    return [
        _ticket(
            t,
            requester=email,
            businessName=business,
            assignee=assignee_email,
            unread=t.unread_by_staff,
        )
        for t, email, business, assignee_email in rows
    ]


def _staff_ticket(session: DbSession, ticket_id: uuid.UUID) -> Ticket:
    ticket = session.get(Ticket, ticket_id)
    if ticket is None:
        raise NotFoundError("Ticket not found.")
    return ticket


@admin_router.get("/tickets/{ticket_id}", summary="A ticket with every message and note")
def ticket_detail(ticket_id: uuid.UUID, access: View, session: DbSession) -> dict[str, Any]:
    ticket = _staff_ticket(session, ticket_id)
    customer = session.get(User, ticket.requester_id)
    assert customer is not None  # noqa: S101 - foreign key
    business = session.get(Business, ticket.business_id) if ticket.business_id else None
    author = aliased(User)
    messages = session.execute(
        select(TicketMessage, author.email)
        .outerjoin(author, author.id == TicketMessage.author_id)
        .where(TicketMessage.ticket_id == ticket.id)
        .order_by(TicketMessage.created_at)
    ).tuples()
    others = session.scalars(
        select(Ticket)
        .where(Ticket.requester_id == customer.id, Ticket.id != ticket.id)
        .order_by(Ticket.created_at.desc())
        .limit(20)
    )
    if ticket.unread_by_staff:
        ticket.unread_by_staff = False
        session.commit()
    return _ticket(
        ticket,
        assigneeId=str(ticket.assignee_id) if ticket.assignee_id else None,
        customer={
            "id": str(customer.id),
            "email": customer.email,
            "name": customer.display_name,
            "status": customer.status.value,
            "joinedAt": customer.created_at.isoformat(),
            "lastSeenAt": customer.last_seen_at.isoformat() if customer.last_seen_at else None,
            "businessName": business.name if business else None,
        },
        messages=[_message(m, email) for m, email in messages],
        otherTickets=[_ticket(t) for t in others],
    )


class StaffReply(RequestSchema):
    body: Body
    internal: bool = False


@admin_router.post(
    "/tickets/{ticket_id}/messages",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Reply to the customer, or add an internal note",
)
def staff_reply(ticket_id: uuid.UUID, body: StaffReply, access: Handle, session: DbSession) -> None:
    ticket = _staff_ticket(session, ticket_id)
    audit(
        session,
        access.user,
        "ticket_note_added" if body.internal else "ticket_replied",
        "ticket",
        ticket.id,
        number=ticket.number,
    )
    service.staff_reply(session, access.user, ticket, body.body, internal=body.internal)


class TicketUpdate(RequestSchema):
    status: TicketStatus | None = None
    priority: TicketPriority | None = None
    assignee_id: uuid.UUID | None = None
    unassign: bool = False


@admin_router.patch("/tickets/{ticket_id}", summary="Change status, priority or who handles it")
def update_ticket(
    ticket_id: uuid.UUID, body: TicketUpdate, access: Handle, session: DbSession
) -> dict[str, Any]:
    ticket = _staff_ticket(session, ticket_id)
    changes: dict[str, Any] = {}
    if body.status and body.status is not ticket.status:
        changes["status"] = body.status.value
        service.set_status(ticket, body.status)
    if body.priority and body.priority is not ticket.priority:
        changes["priority"] = body.priority.value
        ticket.priority = body.priority
    if body.unassign or body.assignee_id:
        target = body.assignee_id if not body.unassign else None
        # Support staff take tickets themselves; assigning to someone else is for admins.
        if target != access.user.id and Permission.USERS_MANAGE not in access.permissions:
            raise PermissionDeniedError("Only admins assign tickets to other staff.")
        if target is not None:
            person = session.get(User, target)
            if person is None or person.platform_role is PlatformRole.USER:
                raise UnprocessableError("Tickets can only go to platform staff.")
        if target != ticket.assignee_id:
            changes["assignee"] = str(target) if target else None
            ticket.assignee_id = target
    if changes:
        audit(session, access.user, "ticket_updated", "ticket", ticket.id, **changes)
        session.commit()
    return _ticket(ticket)


@admin_router.get("/staff", summary="Platform staff (for assigning tickets)")
def staff(access: View, session: DbSession) -> list[dict[str, str]]:
    people = session.scalars(
        select(User).where(User.platform_role != PlatformRole.USER).order_by(User.email)
    )
    return [{"id": str(u.id), "email": u.email, "role": u.platform_role.value} for u in people]


# --- Customer notes (CRM) ----------------------------------------------------------------------


class NoteRequest(RequestSchema):
    body: Annotated[MultilineText, Field(min_length=2, max_length=2000)]


@admin_router.get("/users/{user_id}/notes", summary="Staff notes about a customer")
def customer_notes(user_id: uuid.UUID, access: View, session: DbSession) -> list[dict[str, Any]]:
    author = aliased(User)
    notes = session.execute(
        select(CustomerNote, author.email)
        .outerjoin(author, author.id == CustomerNote.author_id)
        .where(CustomerNote.user_id == user_id)
        .order_by(CustomerNote.created_at.desc())
    ).tuples()
    return [
        {"id": str(n.id), "body": n.body, "author": email, "at": n.created_at.isoformat()}
        for n, email in notes
    ]


@admin_router.post(
    "/users/{user_id}/notes",
    status_code=status.HTTP_201_CREATED,
    summary="Add a note about a customer",
)
def add_note(
    user_id: uuid.UUID, body: NoteRequest, access: Handle, session: DbSession
) -> dict[str, str]:
    if session.get(User, user_id) is None:
        raise NotFoundError("User not found.")
    note = CustomerNote(user_id=user_id, author_id=access.user.id, body=body.body)
    session.add(note)
    session.flush()
    audit(session, access.user, "customer_note_added", "user", user_id)
    session.commit()
    return {"id": str(note.id)}
