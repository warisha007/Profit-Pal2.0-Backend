"""Assistant answers and briefings (with the facts they used), feedback, and usage for caps."""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import Boolean, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base, BusinessRow, TimestampMixin


class AiInsight(BusinessRow, TimestampMixin, Base):
    """One answer or briefing. Questions are business data: stored here (RLS, per business),
    never written to logs."""

    __tablename__ = "ai_insights"
    __table_args__ = (Index("ix_ai_insights_business_created", "business_id", "created_at"),)

    kind: Mapped[str] = mapped_column(String(20))  # "answer" | "briefing"
    question: Mapped[str | None] = mapped_column(Text)
    intent: Mapped[str] = mapped_column(String(20))
    period_from: Mapped[date]
    period_to: Mapped[date]
    answer: Mapped[str] = mapped_column(Text)
    facts: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    limitations: Mapped[list[str]] = mapped_column(JSONB)
    source: Mapped[str] = mapped_column(String(20))  # "ai" | "template"
    model: Mapped[str | None] = mapped_column(String(160))
    prompt_version: Mapped[str] = mapped_column(String(40))
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))


class AiFeedback(BusinessRow, TimestampMixin, Base):
    __tablename__ = "ai_feedback"
    __table_args__ = (
        UniqueConstraint("insight_id", "user_id", name="uq_ai_feedback_insight_user"),
    )

    insight_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ai_insights.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    correct: Mapped[bool] = mapped_column(Boolean)


class UsageRecord(BusinessRow, TimestampMixin, Base):
    """One assistant request, for the daily cap and cost tracking (no text)."""

    __tablename__ = "usage_records"
    __table_args__ = (Index("ix_usage_records_business_created", "business_id", "created_at"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    kind: Mapped[str] = mapped_column(String(20))  # "ask"
    model: Mapped[str | None] = mapped_column(String(160))  # None: answered without AI
