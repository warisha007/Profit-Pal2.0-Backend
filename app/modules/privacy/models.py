import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, ForeignKey, Index, text
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base, BusinessRow, TimestampMixin, string_enum


class DeletionStatus(StrEnum):
    PENDING = "pending"  # cooling-off period; the owner can cancel
    CANCELLED = "cancelled"
    COMPLETED = "completed"  # set by scripts/delete_workspace.py just before the data goes


class DeletionRequest(BusinessRow, TimestampMixin, Base):
    """The owner asked for the whole workspace to be deleted. See PRIVACY.md for the process."""

    __tablename__ = "deletion_requests"
    __table_args__ = (
        # At most one open request per business.
        Index(
            "uq_deletion_requests_pending",
            "business_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    status: Mapped[DeletionStatus] = mapped_column(string_enum(DeletionStatus))
    requested_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    delete_after: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
