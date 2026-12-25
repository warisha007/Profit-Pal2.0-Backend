"""Append-only record of who changed what. No API edits or deletes these rows."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base, BusinessScopedMixin, UUIDPrimaryKeyMixin


class AuditEvent(UUIDPrimaryKeyMixin, BusinessScopedMixin, Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_entity", "business_id", "entity_type", "entity_id", "created_at"),
    )

    entity_type: Mapped[str] = mapped_column(String(40))  # e.g. "transaction"
    entity_id: Mapped[uuid.UUID]
    action: Mapped[str] = mapped_column(String(20))  # created, updated, archived, ...
    # NULL for changes made by the system (e.g. drafts generated from a recurring template).
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Only the fields that changed: their values before and after.
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
