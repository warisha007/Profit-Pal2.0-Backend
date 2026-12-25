"""Security monitoring: events, suspicious-activity alerts, API activity per hour, feature flags."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base, UUIDPrimaryKeyMixin, string_enum


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    DANGER = "danger"


class SecurityEvent(UUIDPrimaryKeyMixin, Base):
    """Something security-relevant happened (refused access, bad token, role change, export...)."""

    __tablename__ = "security_events"
    __table_args__ = (
        Index("ix_security_events_created", "created_at"),
        Index("ix_security_events_kind_created", "kind", "created_at"),
    )

    kind: Mapped[str] = mapped_column(String(60))
    severity: Mapped[Severity] = mapped_column(string_enum(Severity))
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(300))
    path: Mapped[str | None] = mapped_column(String(200))
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AlertStatus(StrEnum):
    OPEN = "open"
    REVIEWED = "reviewed"
    DISMISSED = "dismissed"


class SecurityAlert(UUIDPrimaryKeyMixin, Base):
    """Suspicious activity found by a rule. Repeats of the same finding raise its count."""

    __tablename__ = "security_alerts"
    __table_args__ = (Index("ix_security_alerts_rule_key_status", "rule", "subject_key", "status"),)

    rule: Mapped[str] = mapped_column(String(60))
    subject_key: Mapped[str] = mapped_column(String(120))  # the IP or account it is about
    severity: Mapped[Severity] = mapped_column(string_enum(Severity))
    title: Mapped[str] = mapped_column(String(200))
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    count: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[AlertStatus] = mapped_column(string_enum(AlertStatus))
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    review_note: Mapped[str | None] = mapped_column(String(500))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApiActivity(Base):
    """Requests per hour, by API area and result (2xx / 4xx / 5xx)."""

    __tablename__ = "api_activity"

    hour: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    area: Mapped[str] = mapped_column(String(40), primary_key=True)
    result: Mapped[str] = mapped_column(String(3), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0)


class FeatureFlag(Base):
    """A feature switched on or off for everyone (no row: on)."""

    __tablename__ = "feature_flags"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class FeatureOverride(Base):
    """A feature switched on or off for one business, whatever the global switch says."""

    __tablename__ = "feature_overrides"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="CASCADE"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean)
