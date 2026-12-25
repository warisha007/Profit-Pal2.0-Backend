"""Account activity: sign-ins (login history) and the days an account used ProfitPal.

Used for the admin overview (daily / weekly / monthly active users) and an account's activity.
IP address and browser are kept for security review only, and pruned after RETENTION_DAYS.
"""

import uuid
from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base, UUIDPrimaryKeyMixin


class LoginEvent(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "login_events"
    # One row per sign-in: many requests carry the same sign-in time.
    __table_args__ = (UniqueConstraint("user_id", "signed_in_at"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    signed_in_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    method: Mapped[str] = mapped_column(String(30))  # password, otp, magiclink, oauth, ...
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ActivityDay(Base):
    """An account used ProfitPal on this (UTC) day."""

    __tablename__ = "user_activity_days"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    day: Mapped[date] = mapped_column(Date, primary_key=True, index=True)
