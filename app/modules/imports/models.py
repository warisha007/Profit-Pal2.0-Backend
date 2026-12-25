"""Staged imports: a batch, its rows, and saved column mappings."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import (
    Base,
    BusinessListItem,
    BusinessRow,
    TimestampMixin,
    active_name_index,
    string_enum,
)


class BatchStatus(StrEnum):
    UPLOADED = "uploaded"  # file read, waiting for a column mapping
    VALIDATING = "validating"  # rows being checked (background for large files)
    READY = "ready"  # preview ready to confirm
    CONFIRMING = "confirming"
    CONFIRMED = "confirmed"
    REVERTED = "reverted"
    FAILED = "failed"  # e.g. the server restarted mid-way; upload again


class RowStatus(StrEnum):
    PENDING = "pending"  # not checked yet
    VALID = "valid"
    DUPLICATE = "duplicate"  # valid but looks already recorded; skipped unless included
    REJECTED = "rejected"
    SKIPPED = "skipped"  # nothing to import (e.g. blank amount, Shopify line-item row)
    IMPORTED = "imported"


class ImportBatch(BusinessRow, TimestampMixin, Base):
    __tablename__ = "import_batches"
    __table_args__ = (Index("ix_import_batches_business_created", "business_id", "created_at"),)

    file_name: Mapped[str] = mapped_column(String(255))
    status: Mapped[BatchStatus] = mapped_column(string_enum(BatchStatus))
    headers: Mapped[list[str]] = mapped_column(JSONB)
    mapping: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    total_rows: Mapped[int] = mapped_column(Integer)
    processed_rows: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reverted_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    reverted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ImportRow(BusinessRow, Base):
    __tablename__ = "import_rows"
    __table_args__ = (
        Index("ix_import_rows_batch_line", "batch_id", "line"),
        Index("ix_import_rows_batch_status", "batch_id", "status"),
    )

    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("import_batches.id", ondelete="CASCADE"))
    line: Mapped[int]  # row number in the file (header = 1)
    raw: Mapped[list[str]] = mapped_column(JSONB)  # cell values as text
    parsed: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # the transaction to create
    status: Mapped[RowStatus] = mapped_column(string_enum(RowStatus))
    error: Mapped[str | None] = mapped_column(String(300))
    duplicate_of: Mapped[str | None] = mapped_column(String(80))  # transaction id or "line N"
    include: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("transactions.id", ondelete="RESTRICT")
    )


class MappingTemplate(BusinessListItem, Base):
    """A saved column mapping (e.g. "HBL statement"), remembered per business."""

    __tablename__ = "mapping_templates"
    __table_args__ = (active_name_index("mapping_templates"),)

    mapping: Mapped[dict[str, Any]] = mapped_column(JSONB)
