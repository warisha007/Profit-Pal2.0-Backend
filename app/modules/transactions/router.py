import uuid
from datetime import date
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request, Response, UploadFile, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import (
    CurrentBusiness,
    CurrentUser,
    DbSession,
    ManagedBusiness,
    get_settings,
)
from app.core.config import Settings
from app.core.exceptions import UnprocessableError
from app.infrastructure.storage import FileStorage
from app.modules.audit import service as audit
from app.modules.businesses.models import Business
from app.modules.businesses.service import require_profile
from app.modules.categories.models import CategoryKind
from app.modules.transactions import attachments, recurring, service
from app.modules.transactions.models import Attachment, RecurringTemplate, Transaction
from app.modules.transactions.schemas import (
    AttachmentResponse,
    AuditEventResponse,
    BatchCreateRequest,
    CreateTemplateRequest,
    CreateTransactionRequest,
    PaymentFilter,
    SortOrder,
    StatusFilter,
    SummaryResponse,
    TemplateResponse,
    TransactionResponse,
    UpdateTemplateRequest,
    UpdateTransactionRequest,
)
from app.shared.lists import get_item
from app.shared.money import format_amount
from app.shared.schemas import Page, PageParams, RequestSchema

router = APIRouter(tags=["transactions"])
# Transactions start no earlier than 1990 (EARLIEST_DATE), so "all time" fits in 50 years.
MAX_SUMMARY_DAYS = 366 * 50


def get_storage(request: Request) -> FileStorage:
    storage: FileStorage = request.app.state.storage
    return storage


Storage = Annotated[FileStorage, Depends(get_storage)]
AppSettings = Annotated[Settings, Depends(get_settings)]


def _get_transaction(
    session: Session, business: Business, transaction_id: uuid.UUID
) -> Transaction:
    return get_item(session, Transaction, business.id, transaction_id, "transaction")


def _responses(
    session: Session, business: Business, items: list[Transaction]
) -> list[TransactionResponse]:
    today = service.business_today(business)
    names = service.category_names(session, business, {item.category_id for item in items})
    counts = service.attachment_counts(session, [item.id for item in items])

    return [
        TransactionResponse(
            id=item.id,
            kind=item.kind,
            occurred_on=item.occurred_on,
            amount=format_amount(item.amount, item.currency),
            currency=item.currency,
            category_id=item.category_id,
            category_name=names.get(item.category_id, ""),
            description=item.description,
            counterparty=item.counterparty,
            payment_status=item.payment_status,
            amount_paid=format_amount(item.amount_paid, item.currency),
            outstanding=format_amount(service.outstanding(item), item.currency),
            due_on=item.due_on,
            is_overdue=service.is_overdue(item, today),
            paid_on=item.paid_on,
            quantity=None if item.quantity is None else f"{item.quantity.normalize():f}",
            tax_rate_id=item.tax_rate_id,
            sales_channel_id=item.sales_channel_id,
            sales_order_id=item.sales_order_id,
            product_id=item.product_id,
            service_id=item.service_id,
            client_id=item.client_id,
            project_id=item.project_id,
            status=item.status,
            source=item.source,
            recurring_template_id=item.recurring_template_id,
            possible_duplicate_of=None if item.duplicate_dismissed else item.duplicate_of_id,
            attachment_count=counts.get(item.id, 0),
            archived_at=item.archived_at,
            version=item.version,
            created_by=item.created_by,
            updated_by=item.updated_by,
            created_at=item.created_at,
            updated_at=item.updated_at,
        )
        for item in items
    ]


def _response(session: Session, business: Business, item: Transaction) -> TransactionResponse:
    session.refresh(item)
    return _responses(session, business, [item])[0]


def _ids(text: str | None) -> list[uuid.UUID]:
    if not text:
        return []
    try:
        return [uuid.UUID(part.strip()) for part in text.split(",") if part.strip()][:200]
    except ValueError:
        message = "categoryId must be category ids separated by commas."
        raise UnprocessableError(
            message, details=[{"field": "categoryId", "message": message, "type": "invalid"}]
        ) from None


def _check_range(date_from: date | None, date_to: date | None) -> None:
    if date_from and date_to and date_from > date_to:
        message = "The start date must be on or before the end date."
        raise UnprocessableError(
            message, details=[{"field": "dateFrom", "message": message, "type": "invalid"}]
        )


@router.get("/transactions", response_model=Page[TransactionResponse], summary="List transactions")
def list_transactions(
    business: CurrentBusiness,
    session: DbSession,
    page: Annotated[PageParams, Depends()],
    date_from: Annotated[date | None, Query(alias="dateFrom")] = None,
    date_to: Annotated[date | None, Query(alias="dateTo")] = None,
    kind: Annotated[list[CategoryKind] | None, Query()] = None,
    # One id, or several separated by commas (a drill-down lists exactly a metric's categories).
    category_id: Annotated[str | None, Query(alias="categoryId", max_length=4000)] = None,
    paid_from: Annotated[date | None, Query(alias="paidFrom")] = None,
    paid_to: Annotated[date | None, Query(alias="paidTo")] = None,
    owed_on: Annotated[date | None, Query(alias="owedOn")] = None,
    payment: PaymentFilter | None = None,
    status_filter: Annotated[StatusFilter, Query(alias="status")] = StatusFilter.ALL,
    q: Annotated[str | None, Query(max_length=100)] = None,
    product_id: Annotated[uuid.UUID | None, Query(alias="productId")] = None,
    service_id: Annotated[uuid.UUID | None, Query(alias="serviceId")] = None,
    client_id: Annotated[uuid.UUID | None, Query(alias="clientId")] = None,
    project_id: Annotated[uuid.UUID | None, Query(alias="projectId")] = None,
    channel_id: Annotated[uuid.UUID | None, Query(alias="channelId")] = None,
    order_id: Annotated[uuid.UUID | None, Query(alias="orderId")] = None,
    include_archived: Annotated[bool, Query(alias="includeArchived")] = False,
    sort: SortOrder = SortOrder.NEWEST,
) -> Page[TransactionResponse]:
    _check_range(date_from, date_to)
    recurring.catch_up(session, business)
    filters = service.Filters(
        date_from=date_from,
        date_to=date_to,
        kinds=kind or [],
        category_ids=_ids(category_id),
        paid_from=paid_from,
        paid_to=paid_to,
        owed_on=owed_on,
        payment=payment,
        status=status_filter,
        search=q or None,
        product_id=product_id,
        service_id=service_id,
        client_id=client_id,
        project_id=project_id,
        channel_id=channel_id,
        order_id=order_id,
        include_archived=include_archived,
    )
    items, total = service.list_transactions(
        session, business, filters, sort=sort, limit=page.limit, offset=page.offset
    )
    return Page[TransactionResponse](
        items=_responses(session, business, items),
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/transactions",
    status_code=status.HTTP_201_CREATED,
    response_model=TransactionResponse,
    summary="Record a transaction",
)
def create_transaction(
    body: CreateTransactionRequest, business: ManagedBusiness, user: CurrentUser, session: DbSession
) -> TransactionResponse:
    transaction = service.create_transaction(session, business, user, body)
    session.commit()
    return _response(session, business, transaction)


@router.post(
    "/transactions/batch",
    status_code=status.HTTP_201_CREATED,
    response_model=list[TransactionResponse],
    summary="Record several transactions at once (all or nothing)",
)
def create_batch(
    body: BatchCreateRequest, business: ManagedBusiness, user: CurrentUser, session: DbSession
) -> list[TransactionResponse]:
    created: list[Transaction] = []
    for index, item in enumerate(body.items):
        try:
            created.append(
                service.create_transaction(session, business, user, item, source=body.source)
            )
        except UnprocessableError as error:
            # Point at the line that failed, e.g. items.2.amount.
            for detail in error.details or []:
                detail["field"] = f"items.{index}.{detail.get('field', '')}"
            raise
    session.commit()
    for transaction in created:
        session.refresh(transaction)
    return _responses(session, business, created)


@router.get(
    "/transactions/summary", response_model=SummaryResponse, summary="Totals for a date range"
)
def summary(
    business: CurrentBusiness,
    session: DbSession,
    date_from: Annotated[date | None, Query(alias="dateFrom")] = None,
    date_to: Annotated[date | None, Query(alias="dateTo")] = None,
) -> SummaryResponse:
    recurring.catch_up(session, business)
    today = service.business_today(business)
    start, end = date_from or today, date_to or today
    _check_range(start, end)
    if (end - start).days > MAX_SUMMARY_DAYS:
        message = "Choose a range of at most 50 years."
        raise UnprocessableError(
            message, details=[{"field": "dateTo", "message": message, "type": "invalid"}]
        )
    totals = service.summarize(session, business, start, end)
    currency = require_profile(business).base_currency
    return SummaryResponse(
        date_from=start,
        date_to=end,
        currency=currency,
        income=format_amount(totals.income, currency),
        cost_of_sales=format_amount(totals.cost_of_sales, currency),
        expenses=format_amount(totals.expenses, currency),
        gross_profit=format_amount(totals.gross_profit, currency),
        net_profit=format_amount(totals.net_profit, currency),
        transaction_count=totals.count,
        draft_count=totals.drafts,
        receivable=format_amount(totals.receivable, currency),
        payable=format_amount(totals.payable, currency),
    )


@router.get(
    "/transactions/{transaction_id}",
    response_model=TransactionResponse,
    summary="Get a transaction",
)
def get_transaction(
    transaction_id: uuid.UUID, business: CurrentBusiness, session: DbSession
) -> TransactionResponse:
    return _responses(session, business, [_get_transaction(session, business, transaction_id)])[0]


@router.patch(
    "/transactions/{transaction_id}",
    response_model=TransactionResponse,
    summary="Edit, confirm, archive or restore a transaction",
)
def update_transaction(
    transaction_id: uuid.UUID,
    body: UpdateTransactionRequest,
    business: ManagedBusiness,
    user: CurrentUser,
    session: DbSession,
) -> TransactionResponse:
    transaction = _get_transaction(session, business, transaction_id)
    service.update_transaction(session, business, user, transaction, body)
    session.commit()
    return _response(session, business, transaction)


@router.get(
    "/transactions/{transaction_id}/history",
    response_model=list[AuditEventResponse],
    summary="Who changed what, newest first",
)
def transaction_history(
    transaction_id: uuid.UUID, business: CurrentBusiness, session: DbSession
) -> list[AuditEventResponse]:
    transaction = _get_transaction(session, business, transaction_id)
    return [
        AuditEventResponse(
            id=event.id,
            action=event.action,
            actor_name=None if user is None else (user.display_name or user.email),
            created_at=event.created_at,
            before=event.before,
            after=event.after,
        )
        for event, user in audit.history(session, business.id, service.ENTITY, transaction.id)
    ]


# --- Attachments ----------------------------------------------------------------------------


def _attachment(item: Attachment) -> AttachmentResponse:
    return AttachmentResponse.model_validate(item)


@router.get(
    "/transactions/{transaction_id}/attachments",
    response_model=list[AttachmentResponse],
    summary="List a transaction's attachments",
)
def list_attachments(
    transaction_id: uuid.UUID, business: CurrentBusiness, session: DbSession
) -> list[AttachmentResponse]:
    transaction = _get_transaction(session, business, transaction_id)
    items = session.scalars(
        select(Attachment)
        .where(Attachment.transaction_id == transaction.id, Attachment.archived_at.is_(None))
        .order_by(Attachment.created_at)
    )
    return [_attachment(item) for item in items]


@router.post(
    "/transactions/{transaction_id}/attachments",
    status_code=status.HTTP_201_CREATED,
    response_model=AttachmentResponse,
    summary="Attach a receipt or invoice (PDF, JPG, PNG, WEBP)",
)
async def upload_attachment(
    transaction_id: uuid.UUID,
    file: UploadFile,
    business: ManagedBusiness,
    user: CurrentUser,
    session: DbSession,
    storage: Storage,
    settings: AppSettings,
) -> AttachmentResponse:
    transaction = _get_transaction(session, business, transaction_id)
    data = await file.read(settings.max_upload_bytes + 1)
    attachment = attachments.add_attachment(
        session,
        storage,
        business,
        user,
        transaction,
        file_name=file.filename,
        data=data,
        max_bytes=settings.max_upload_bytes,
    )
    session.commit()
    return _attachment(attachment)


@router.get(
    "/transactions/{transaction_id}/attachments/{attachment_id}/content",
    response_class=Response,
    summary="Download an attachment",
)
def download_attachment(
    transaction_id: uuid.UUID,
    attachment_id: uuid.UUID,
    business: CurrentBusiness,
    session: DbSession,
    storage: Storage,
) -> Response:
    attachment = attachments.get_attachment(session, business, transaction_id, attachment_id)
    data = storage.get(attachment.storage_path)
    disposition = f"attachment; filename*=UTF-8''{quote(attachment.file_name)}"
    return Response(
        content=data,
        media_type=attachment.content_type,
        headers={"Content-Disposition": disposition},
    )


class RemoveAttachmentRequest(RequestSchema):
    archived: bool


@router.patch(
    "/transactions/{transaction_id}/attachments/{attachment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Remove an attachment (kept in history)",
)
def remove_attachment(
    transaction_id: uuid.UUID,
    attachment_id: uuid.UUID,
    body: RemoveAttachmentRequest,
    business: ManagedBusiness,
    user: CurrentUser,
    session: DbSession,
) -> Response:
    attachment = attachments.get_attachment(session, business, transaction_id, attachment_id)
    if body.archived:
        attachments.remove_attachment(session, business, user, attachment)
        session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Recurring templates --------------------------------------------------------------------


def _templates(
    session: Session, business: Business, items: list[RecurringTemplate]
) -> list[TemplateResponse]:
    names = service.category_names(session, business, {item.category_id for item in items})
    return [
        TemplateResponse(
            id=item.id,
            name=item.name,
            kind=item.kind,
            category_id=item.category_id,
            category_name=names.get(item.category_id, ""),
            amount=format_amount(item.amount, item.currency),
            description=item.description,
            counterparty=item.counterparty,
            payment_status=item.payment_status,
            product_id=item.product_id,
            service_id=item.service_id,
            client_id=item.client_id,
            project_id=item.project_id,
            frequency=item.frequency,
            start_on=item.start_on,
            next_on=item.next_on,
            end_on=item.end_on,
            active=item.active,
            archived_at=item.archived_at,
            created_at=item.created_at,
        )
        for item in items
    ]


@router.get(
    "/recurring-templates",
    response_model=list[TemplateResponse],
    summary="List recurring templates",
)
def list_templates(
    business: CurrentBusiness,
    session: DbSession,
    include_archived: Annotated[bool, Query(alias="includeArchived")] = False,
) -> list[TemplateResponse]:
    recurring.catch_up(session, business)
    query = select(RecurringTemplate).where(RecurringTemplate.business_id == business.id)
    if not include_archived:
        query = query.where(RecurringTemplate.archived_at.is_(None))
    items = list(session.scalars(query.order_by(RecurringTemplate.next_on, RecurringTemplate.name)))
    return _templates(session, business, items)


@router.post(
    "/recurring-templates",
    status_code=status.HTTP_201_CREATED,
    response_model=TemplateResponse,
    summary="Create a recurring template",
)
def create_template(
    body: CreateTemplateRequest, business: ManagedBusiness, user: CurrentUser, session: DbSession
) -> TemplateResponse:
    template = recurring.create_template(session, business, user, body)
    session.commit()
    recurring.catch_up(session, business)  # a start date of today or earlier creates drafts now
    session.refresh(template)
    return _templates(session, business, [template])[0]


@router.patch(
    "/recurring-templates/{template_id}",
    response_model=TemplateResponse,
    summary="Edit, pause or archive a recurring template",
)
def update_template(
    template_id: uuid.UUID,
    body: UpdateTemplateRequest,
    business: ManagedBusiness,
    user: CurrentUser,
    session: DbSession,
) -> TemplateResponse:
    template = get_item(session, RecurringTemplate, business.id, template_id, "recurring template")
    recurring.update_template(session, business, user, template, body)
    session.commit()
    session.refresh(template)
    return _templates(session, business, [template])[0]
