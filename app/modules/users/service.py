"""User account use cases."""

import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import AuthenticationError, ConflictError, PermissionDeniedError
from app.infrastructure.authentication.token_verifier import VerifiedIdentity
from app.modules.users.models import AccountStatus, PlatformRole, User
from app.modules.users.rules import display_name_from_provider

logger = logging.getLogger(__name__)


def resolve_current_user(session: Session, identity: VerifiedIdentity) -> User:
    """Return the account for a verified identity, creating it on first sign-in.

    Accounts are provisioned just-in-time from the token, so no separate registration call
    (which a client could forge) exists. The email is kept in sync with the provider.
    """
    user = _find_by_subject(session, identity.subject)
    if user is None:
        user = _provision(session, identity)
    else:
        changed = False
        if identity.email and user.email != identity.email.lower():
            user.email = identity.email.lower()
            changed = True
        if user.email_verified != identity.email_verified:
            user.email_verified = identity.email_verified
            changed = True
        if changed:
            _commit_or_conflict(session)

    if user.status is not AccountStatus.ACTIVE:
        message = {
            AccountStatus.PENDING: "Your account is waiting for approval. We'll let you in soon.",
            AccountStatus.SUSPENDED: "This account is suspended. Contact support.",
            AccountStatus.DELETED: "This account has been deleted.",
        }.get(user.status, "This account has been deactivated.")
        raise PermissionDeniedError(message, code=f"account_{user.status.value}")
    return user


def update_profile(session: Session, user: User, *, display_name: str) -> User:
    """The display name is owned by ProfitPal after sign-up (it is not re-synced from tokens)."""
    user.display_name = display_name
    session.commit()
    return user


def _find_by_subject(session: Session, subject: str) -> User | None:
    return session.scalar(select(User).where(User.auth_subject == subject))


def _provision(session: Session, identity: VerifiedIdentity) -> User:
    from app.modules.platform.service import setting

    if not setting(session, "signups_open"):
        raise PermissionDeniedError("New sign-ups are closed for now.", code="signups_closed")
    if not identity.email:
        raise AuthenticationError("The access token has no email claim.", code="invalid_token")

    user = User(
        auth_subject=identity.subject,
        email=identity.email.lower(),
        display_name=display_name_from_provider(identity.name),
        platform_role=PlatformRole.USER,
        email_verified=identity.email_verified,
        status=AccountStatus.ACTIVE,  # everyone can sign up and use the free trial
    )
    session.add(user)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        # A concurrent first request may have provisioned the same subject already.
        existing = _find_by_subject(session, identity.subject)
        if existing is not None:
            return existing
        raise ConflictError(
            "This email is already linked to another account.", code="email_in_use"
        ) from None
    logger.info("user provisioned", extra={"user_id": str(user.id)})
    return user


def _commit_or_conflict(session: Session) -> None:
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise ConflictError(
            "This email is already linked to another account.", code="email_in_use"
        ) from None
