"""Alerts: rule settings, the alerts they raise (with evidence) and feedback on them."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Numeric, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base, BusinessRow, TimestampMixin, string_enum


class AlertStatus(StrEnum):
    ACTIVE = "active"
    DISMISSED = "dismissed"
    RESOLVED = "resolved"  # no longer true at the last evaluation


class AlertRule(BusinessRow, TimestampMixin, Base):
    """A business's setting for one rule (no row: the rule's defaults apply)."""

    __tablename__ = "alert_rules"
    __table_args__ = (
        UniqueConstraint("business_id", "rule_key", name="uq_alert_rules_business_rule"),
    )

    rule_key: Mapped[str] = mapped_column(String(40))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    threshold: Mapped[Decimal] = mapped_column(Numeric(12, 3))
    updated_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))


class Alert(BusinessRow, TimestampMixin, Base):
    __tablename__ = "alerts"
    __table_args__ = (
        UniqueConstraint("business_id", "fingerprint", name="uq_alerts_business_fingerprint"),
        Index("ix_alerts_business_status", "business_id", "status"),
    )

    rule_key: Mapped[str] = mapped_column(String(40))
    fingerprint: Mapped[str] = mapped_column(String(200))  # the same finding keeps one alert
    status: Mapped[AlertStatus] = mapped_column(string_enum(AlertStatus))
    severity: Mapped[str] = mapped_column(String(10))  # "warning" | "critical"
    title: Mapped[str] = mapped_column(String(200))
    metric: Mapped[str] = mapped_column(String(200))  # e.g. "Gross margin 12.5%"
    comparison: Mapped[str] = mapped_column(String(300))  # what it is compared with, in words
    compared_from: Mapped[date]
    compared_to: Mapped[date]
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)  # [{label, value, filters}]
    next_step: Mapped[str] = mapped_column(String(300))
    next_step_link: Mapped[str] = mapped_column(String(500))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dismissed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )


class AlertFeedback(BusinessRow, TimestampMixin, Base):
    """'Was this useful?' answers; useful vs not feeds the trust metric."""

    __tablename__ = "alert_feedback"
    __table_args__ = (UniqueConstraint("alert_id", "user_id", name="uq_alert_feedback_alert_user"),)

    alert_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("alerts.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    useful: Mapped[bool] = mapped_column(Boolean)


class AlertRun(Base):
    """When a business's alerts were last evaluated (opening alerts re-evaluates if stale)."""

    __tablename__ = "alert_runs"

    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="RESTRICT"), primary_key=True
    )
    evaluated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
