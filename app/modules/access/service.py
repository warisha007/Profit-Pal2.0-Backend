"""Permission service: what the signed-in account may do, computed once per request."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import PermissionDeniedError
from app.modules.access.permissions import (
    BUSINESS_PERMISSIONS,
    BUSINESS_ROLE_PERMISSIONS,
    PLATFORM_ROLE_PERMISSIONS,
    BusinessRole,
    Permission,
)
from app.modules.businesses.models import Business
from app.modules.businesses.service import business_not_set_up, find_business_for_owner
from app.modules.platform.models import SupportSession
from app.modules.users.models import User


@dataclass(frozen=True, slots=True)
class AccessContext:
    user: User
    business: Business | None
    business_role: BusinessRole | None
    permissions: frozenset[Permission]
    support_session_id: uuid.UUID | None = None  # set: staff viewing a business, read-only

    def require(self, permission: Permission) -> None:
        if permission in self.permissions:
            return
        if permission in BUSINESS_PERMISSIONS and self.business is None:
            raise business_not_set_up()
        raise PermissionDeniedError()


def business_role_for(user: User, business: Business | None) -> BusinessRole | None:
    if business is not None and business.owner_user_id == user.id:
        return BusinessRole.OWNER
    return None


def resolve_support_access(session: Session, user: User, session_id: uuid.UUID) -> AccessContext:
    """Staff viewing one business through a live support session: business read only."""
    support = session.scalar(
        select(SupportSession).where(
            SupportSession.id == session_id,
            SupportSession.admin_id == user.id,
            SupportSession.ended_at.is_(None),
            SupportSession.expires_at > datetime.now(UTC),
        )
    )
    platform = PLATFORM_ROLE_PERMISSIONS[user.platform_role]
    if support is None or Permission.SUPPORT_SESSION not in platform:
        raise PermissionDeniedError(
            "This support session has ended or isn't yours.", code="support_session_invalid"
        )
    business = session.get(Business, support.business_id)
    if business is None:
        raise PermissionDeniedError(
            "This business no longer exists.", code="support_session_invalid"
        )
    return AccessContext(
        user=user,
        business=business,
        business_role=None,
        permissions=platform | {Permission.BUSINESS_READ},  # never BUSINESS_MANAGE
        support_session_id=support.id,
    )


def resolve_access(session: Session, user: User) -> AccessContext:
    business = find_business_for_owner(session, user)
    business_role = business_role_for(user, business)
    permissions = PLATFORM_ROLE_PERMISSIONS[user.platform_role]
    if business_role is not None:
        permissions |= BUSINESS_ROLE_PERMISSIONS[business_role]
    return AccessContext(
        user=user, business=business, business_role=business_role, permissions=permissions
    )
