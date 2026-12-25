"""Workspace deletion requests, and deleting a workspace once its cooling-off period is over."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, UnprocessableError
from app.infrastructure.storage import FileStorage
from app.modules.alerts.models import Alert, AlertFeedback, AlertRule, AlertRun
from app.modules.allocation.models import CostAllocation
from app.modules.assistant.models import AiFeedback, AiInsight, UsageRecord
from app.modules.audit.models import AuditEvent
from app.modules.audit.service import record
from app.modules.businesses.models import Business, BusinessProfile, TaxRate
from app.modules.catalog.models import (
    Client,
    Product,
    ProductCostComponent,
    Project,
    SalesChannel,
    Service,
)
from app.modules.categories.models import Category
from app.modules.imports.models import ImportBatch, ImportRow, MappingTemplate
from app.modules.metrics.models import BalanceCheck
from app.modules.orders.models import SalesOrder, SalesOrderLine
from app.modules.privacy.models import DeletionRequest, DeletionStatus
from app.modules.quick_entry.models import QuickEntryLog
from app.modules.scenarios.models import Budget, Scenario
from app.modules.transactions.models import Attachment, RecurringTemplate, Transaction
from app.modules.users.models import User

COOLING_OFF = timedelta(days=7)


def pending_request(session: Session, business: Business) -> DeletionRequest | None:
    return session.scalar(
        select(DeletionRequest).where(
            DeletionRequest.business_id == business.id,
            DeletionRequest.status == DeletionStatus.PENDING,
        )
    )


def request_deletion(
    session: Session, business: Business, user: User, confirm_name: str
) -> DeletionRequest:
    if confirm_name.strip().lower() != business.name.strip().lower():
        message = "Type the business name exactly to confirm."
        raise UnprocessableError(
            message, details=[{"field": "confirmName", "message": message, "type": "invalid"}]
        )
    if pending_request(session, business) is not None:
        raise ConflictError("A deletion request is already pending.", code="deletion_pending")
    request = DeletionRequest(
        id=uuid.uuid4(),
        business_id=business.id,
        status=DeletionStatus.PENDING,
        requested_by=user.id,
        delete_after=datetime.now(UTC) + COOLING_OFF,
    )
    session.add(request)
    record(
        session,
        business_id=business.id,
        entity_type="workspace",
        entity_id=business.id,
        action="deletion_requested",
        actor_id=user.id,
        after={"delete_after": request.delete_after.isoformat()},
    )
    session.commit()
    return request


def cancel_deletion(session: Session, business: Business, user: User) -> None:
    request = pending_request(session, business)
    if request is None:
        raise ConflictError("There is no pending deletion request.", code="no_deletion_pending")
    request.status, request.cancelled_at = DeletionStatus.CANCELLED, datetime.now(UTC)
    record(
        session,
        business_id=business.id,
        entity_type="workspace",
        entity_id=business.id,
        action="deletion_cancelled",
        actor_id=user.id,
    )
    session.commit()


# Children before parents, so foreign keys (all RESTRICT) are satisfied.
_DELETE_ORDER: tuple[type, ...] = (
    AuditEvent,
    Budget,
    Scenario,
    AiFeedback,
    AiInsight,
    UsageRecord,
    AlertFeedback,
    Alert,
    AlertRule,
    AlertRun,
    QuickEntryLog,
    Attachment,
    ImportRow,
    Transaction,
    SalesOrderLine,
    SalesOrder,
    RecurringTemplate,
    ImportBatch,
    MappingTemplate,
    CostAllocation,
    BalanceCheck,
    ProductCostComponent,
    Project,
    Client,
    Service,
    SalesChannel,
    Product,
    TaxRate,
    Category,
    DeletionRequest,
)


def delete_workspace(
    session: Session, storage: FileStorage, business_id: uuid.UUID, *, now: datetime
) -> dict[str, int]:
    """Deletes every record of a business whose deletion request is due. The user account and its
    sign-in stay (they are not business data); the owner can then delete it at Supabase."""
    request = session.scalar(
        select(DeletionRequest).where(
            DeletionRequest.business_id == business_id,
            DeletionRequest.status == DeletionStatus.PENDING,
        )
    )
    if request is None:
        raise ValueError("no pending deletion request for this business")
    if request.delete_after > now:
        raise ValueError(f"the cooling-off period ends at {request.delete_after.isoformat()}")

    paths = list(
        session.scalars(
            select(Attachment.storage_path).where(Attachment.business_id == business_id)
        )
    )
    deleted: dict[str, int] = {}
    session.execute(
        update(Transaction)
        .where(Transaction.business_id == business_id)
        .values(duplicate_of_id=None)
    )
    for model in _DELETE_ORDER:
        table = model.__table__  # type: ignore[attr-defined]
        result = session.execute(delete(table).where(table.c.business_id == business_id))
        deleted[table.name] = getattr(result, "rowcount", 0)
    session.execute(delete(BusinessProfile).where(BusinessProfile.business_id == business_id))
    session.execute(delete(Business).where(Business.id == business_id))
    session.commit()
    # Files go after the database commit: a failed file delete leaves an orphan file, never a
    # record pointing at a missing file.
    for path in paths:
        storage.delete(path)
    deleted["attachment files"] = len(paths)
    return deleted
