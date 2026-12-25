"""Platform operations: the admin audit trail, support sessions and account status changes."""

import ipaddress
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableError,
)
from app.modules.businesses.models import Business
from app.modules.platform.models import (
    AccountStatusChange,
    AdminAction,
    PlatformSetting,
    SupportSession,
)
from app.modules.security import service as security
from app.modules.security.models import Severity
from app.modules.users.models import AccountStatus, PlatformRole, User


@dataclass(frozen=True)
class SettingSpec:
    """A platform setting: its default, allowed range, and how the admin page shows it."""

    default: bool | int | str
    group: str
    label: str
    help: str
    minimum: int | None = None
    maximum: int | None = None  # for text: the longest allowed

    def check(self, value: object) -> bool | int | str:
        if type(value) is not type(self.default):
            raise UnprocessableError("That value doesn't fit this setting.")
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            if not (self.minimum or 0) <= value <= (self.maximum or value):
                raise UnprocessableError(f"Choose a number from {self.minimum} to {self.maximum}.")
            return value
        text = str(value).strip()
        if self.maximum is not None and len(text) > self.maximum:
            raise UnprocessableError(f"Use at most {self.maximum} characters.")
        return text


# Every setting staff can change; anything else is refused. Each one is enforced in code.
SETTING_SPECS: dict[str, SettingSpec] = {
    "signups_open": SettingSpec(
        True, "Accounts", "New sign-ups open", "Off: nobody new can create an account."
    ),
    "ai_assistant_enabled": SettingSpec(
        True, "AI features", "AI assistant", "The Assistant page that answers questions."
    ),
    "ai_quick_entry_enabled": SettingSpec(
        True,
        "AI features",
        "AI help in quick entry",
        "Off: quick entry still reads notes with its rules, without the AI.",
    ),
    "assistant_daily_limit": SettingSpec(
        50, "AI features", "Assistant questions per business per day", "Caps AI cost.", 0, 500
    ),
    "support_session_max_minutes": SettingSpec(
        60, "Support", "Longest support session (minutes)", "Staff pick 15, 30 or 60.", 5, 240
    ),
    "maintenance_message": SettingSpec(
        "",
        "Announcements",
        "Message to all users",
        "Shown at the top of every page, e.g. planned maintenance. Empty: no message.",
        maximum=300,
    ),
    "online_payments_enabled": SettingSpec(
        False,
        "Billing",
        "Online payments",
        "Off: customers can't pay online and staff record payments by hand. A payment provider "
        "must also be switched on and configured.",
    ),
    "billing_enforced": SettingSpec(
        False,
        "Billing",
        "Enforce plan limits",
        "On: every feature and allowance follows the customer's plan, and an account whose "
        "15-day trial ended unpaid is locked until it pays (billing, settings, support and "
        "data download stay open). Turn it on together with online payments. Off: everyone "
        "keeps full access (plans and usage are still shown).",
    ),
    "billing_grace_days": SettingSpec(
        7,
        "Billing",
        "Grace period after a missed payment (days)",
        "The paid plan keeps working this long after a payment fails or a period ends unpaid.",
        0,
        30,
    ),
    "admin_idle_minutes": SettingSpec(
        15,
        "Security",
        "Sign staff out after inactivity (minutes)",
        "The admin dashboard signs out when left idle.",
        5,
        120,
    ),
    "admin_reauth_hours": SettingSpec(
        12,
        "Security",
        "Staff must sign in again every (hours)",
        "The admin dashboard asks for the password again after this long.",
        1,
        72,
    ),
    "admin_ip_allowlist": SettingSpec(
        "",
        "Security",
        "Allowed IP addresses for the admin dashboard",
        "Comma-separated addresses or ranges (e.g. 203.0.113.7, 10.0.0.0/8). Empty: any address.",
        maximum=1000,
    ),
}
SETTINGS: dict[str, Any] = {key: spec.default for key, spec in SETTING_SPECS.items()}
DEFAULT_SUPPORT_MINUTES = 30


def audit(
    session: Session,
    actor: User,
    action: str,
    target_type: str,
    target_id: object | None = None,
    **details: Any,
) -> None:
    """Every action by platform staff is recorded (no financial data in `details`)."""
    session.add(
        AdminAction(
            actor_id=actor.id,
            action=action,
            target_type=target_type,
            target_id=None if target_id is None else str(target_id),
            details=details,
        )
    )


def record_support_request(session: Session, access: Any, method: str, path: str) -> None:
    """Each request made in a support session: who looked at which business, and what."""
    session.add(
        AdminAction(
            actor_id=access.user.id,
            action="support_request",
            target_type="business",
            target_id=str(access.business.id),
            details={
                "session": str(access.support_session_id),
                "method": method,
                "path": path[:300],
            },
        )
    )
    session.commit()


def setting(session: Session, key: str) -> Any:
    row = session.get(PlatformSetting, key)
    return SETTINGS[key] if row is None else row.value


def start_support(
    session: Session, admin: User, business_id: uuid.UUID, reason: str, minutes: int
) -> SupportSession:
    limit = int(setting(session, "support_session_max_minutes"))
    if not 5 <= minutes <= limit:
        raise UnprocessableError(f"A support session lasts 5 to {limit} minutes.")
    if session.get(Business, business_id) is None:
        raise NotFoundError("Business not found.")
    now = datetime.now(UTC)
    for open_session in session.scalars(
        select(SupportSession).where(
            SupportSession.admin_id == admin.id, SupportSession.ended_at.is_(None)
        )
    ):
        open_session.ended_at = now  # one business at a time
    support = SupportSession(
        admin_id=admin.id,
        business_id=business_id,
        reason=reason,
        started_at=now,
        expires_at=now + timedelta(minutes=minutes),
    )
    session.add(support)
    session.flush()
    audit(
        session,
        admin,
        "support_session_started",
        "business",
        business_id,
        support_session=str(support.id),
        reason=reason,
        minutes=minutes,
    )
    security.record(
        session,
        "support_session_started",
        Severity.INFO,
        user=admin,
        commit=False,
        business=str(business_id),
        minutes=minutes,
    )
    session.commit()
    return support


def end_support(session: Session, admin: User, support: SupportSession) -> None:
    if support.admin_id != admin.id and admin.platform_role is not PlatformRole.SUPER_ADMIN:
        raise PermissionDeniedError("You can only end your own support sessions.")
    if support.ended_at is None:
        support.ended_at = datetime.now(UTC)
        audit(
            session,
            admin,
            "support_session_ended",
            "business",
            support.business_id,
            support_session=str(support.id),
        )
        session.commit()


# Staff can't act on themselves; only the super admin acts on other staff accounts.
def change_status(
    session: Session, actor: User, user: User, to: AccountStatus, reason: str
) -> None:
    if user.id == actor.id:
        raise ConflictError("You can't change your own account status.", code="own_account")
    if user.platform_role is PlatformRole.SUPER_ADMIN:
        raise ConflictError("The super admin account can't be changed here.", code="super_admin")
    if (
        user.platform_role is not PlatformRole.USER
        and actor.platform_role is not PlatformRole.SUPER_ADMIN
    ):
        raise PermissionDeniedError("Only the super admin can change staff accounts.")
    if user.status is AccountStatus.DELETED:
        raise ConflictError("A deleted account can't be changed.", code="account_deleted")
    if to is AccountStatus.PENDING:
        raise ConflictError("An account can't be put back to pending.", code="invalid_status")
    if user.status is to:
        return
    before = user.status
    user.status = to
    if to is AccountStatus.DELETED:
        # The identity is removed; the business's data is removed through workspace deletion.
        user.email = f"deleted-{user.id}@deleted.invalid"
        user.display_name = None
        user.auth_subject = f"deleted:{user.id}"
        user.platform_role = PlatformRole.USER
    session.add(
        AccountStatusChange(
            user_id=user.id,
            from_status=before.value,
            to_status=to.value,
            reason=reason,
            actor_id=actor.id,
        )
    )
    action = (
        "account_approved"
        if before is AccountStatus.PENDING and to is AccountStatus.ACTIVE
        else f"account_{to.value}"
    )
    audit(session, actor, action, "user", user.id, reason=reason, previous=before.value)
    security.record(
        session,
        action,
        Severity.WARNING
        if to in {AccountStatus.SUSPENDED, AccountStatus.DELETED}
        else Severity.INFO,
        user_id=user.id,
        commit=False,
        by=actor.email,
        reason=reason,
    )
    session.commit()


def change_role(session: Session, actor: User, user: User, role: PlatformRole) -> None:
    if role is PlatformRole.SUPER_ADMIN or user.platform_role is PlatformRole.SUPER_ADMIN:
        raise ConflictError(
            "The super admin role can only be set with the server script.", code="super_admin"
        )
    if user.status is not AccountStatus.ACTIVE:
        raise ConflictError("Only active accounts can become staff.", code="account_inactive")
    if user.platform_role is role:
        return
    before = user.platform_role
    user.platform_role = role
    audit(session, actor, "role_changed", "user", user.id, previous=before.value, role=role.value)
    security.record(
        session,
        "role_changed",
        Severity.WARNING,
        user_id=user.id,
        commit=False,
        by=actor.email,
        previous=before.value,
        role=role.value,
    )
    session.commit()


def parse_allowlist(text: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """'203.0.113.7, 10.0.0.0/8' -> networks; raises UnprocessableError on a bad entry."""
    networks = []
    for part in (p.strip() for p in text.split(",")):
        if not part:
            continue
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            raise UnprocessableError(f"'{part[:50]}' isn't an IP address or range.") from None
    return networks


def ip_allowed(allowlist: str, client_ip: str | None) -> bool:
    networks = parse_allowlist(allowlist)
    if not networks:
        return True
    try:
        address = ipaddress.ip_address(client_ip or "")
    except ValueError:
        return False
    return any(address in network for network in networks)
