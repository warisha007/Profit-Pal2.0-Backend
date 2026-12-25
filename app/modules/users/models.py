from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, DateTime, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.infrastructure.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, string_enum

if TYPE_CHECKING:
    from app.modules.businesses.models import Business


class PlatformRole(StrEnum):
    USER = "user"
    SUPPORT = "support"  # platform staff: read-only support sessions, no billing changes
    ADMIN = "admin"  # platform staff: users, support, billing
    SUPER_ADMIN = "super_admin"  # one per platform; also manages staff and settings


class AccountStatus(StrEnum):
    """Distinct states: deactivated and suspended can be undone, deleted cannot."""

    ACTIVE = "active"
    PENDING = "pending"  # signed up while approval is required; staff approve it
    DEACTIVATED = "deactivated"  # closed (by request), can be reactivated
    SUSPENDED = "suspended"  # blocked by staff, e.g. abuse or non-payment
    DELETED = "deleted"  # identity removed (email anonymised); can never sign in again


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A ProfitPal account, linked to an identity at the external identity provider."""

    __tablename__ = "users"
    __table_args__ = (
        # Release A rule: at most one super admin. Enforced by the database, not just the code.
        Index(
            "uq_users_single_super_admin",
            "platform_role",
            unique=True,
            postgresql_where=text("platform_role = 'super_admin'"),
        ),
        CheckConstraint("email = lower(email)", name="email_lowercase"),
    )

    # Stable user ID from the identity provider (JWT `sub`); never accepted from request bodies.
    auth_subject: Mapped[str] = mapped_column(String(255), unique=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    display_name: Mapped[str | None] = mapped_column(String(120))
    # The provider's word that the person confirmed this email (needed for email-based free use).
    email_verified: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    platform_role: Mapped[PlatformRole] = mapped_column(
        string_enum(PlatformRole),
        default=PlatformRole.USER,
        server_default=PlatformRole.USER.value,
    )
    status: Mapped[AccountStatus] = mapped_column(
        string_enum(AccountStatus),
        default=AccountStatus.ACTIVE,
        server_default=AccountStatus.ACTIVE.value,
    )
    # Activity (see app.modules.activity): the last real sign-in and the last request.
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    business: Mapped[Business | None] = relationship(back_populates="owner")
