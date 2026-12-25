import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base, BusinessScopedMixin, UUIDPrimaryKeyMixin


class QuickEntryLog(UUIDPrimaryKeyMixin, BusinessScopedMixin, Base):
    """Each quick-entry request and what it produced: traceability and the daily AI limit."""

    __tablename__ = "quick_entry_logs"
    __table_args__ = (Index("ix_quick_entry_logs_business_time", "business_id", "created_at"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    text: Mapped[str] = mapped_column(String(2000))
    used_ai: Mapped[bool]
    provider: Mapped[str | None] = mapped_column(String(120))  # e.g. "openrouter:<model>"
    result: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
