"""Request-scoped dependencies: database session, authentication and authorization.

Authorization chain: bearer token -> VerifiedIdentity -> User (active) -> AccessContext
(business, business role, permissions). Route handlers declare the permission they need with
`require_permission(...)` (or the CurrentUser / SuperAdmin / CurrentBusiness shortcuts); none
of them trusts identity, role or tenant IDs supplied by the client.
"""

import logging
import uuid
from collections.abc import Iterator
from typing import Annotated, Any

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import AuthenticationError, PermissionDeniedError, ServiceUnavailableError
from app.infrastructure.authentication.token_verifier import (
    InvalidTokenError,
    SigningKeysUnavailableError,
    TokenVerifier,
    VerifiedIdentity,
)
from app.infrastructure.database.session import session_scope
from app.modules.access.permissions import Permission
from app.modules.access.service import AccessContext, resolve_access, resolve_support_access
from app.modules.activity.service import record_activity
from app.modules.billing import entitlements
from app.modules.businesses.models import Business
from app.modules.businesses.service import business_not_set_up
from app.modules.platform.service import record_support_request
from app.modules.security import service as security
from app.modules.security.models import Severity
from app.modules.users.models import User
from app.modules.users.service import resolve_current_user

logger = logging.getLogger(__name__)

_bearer_scheme = HTTPBearer(auto_error=False, description="Access token from the identity provider")


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def request_context(request: Request) -> security.Context:
    """Where a request came from, for security events."""
    return security.Context(
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        path=request.url.path,
    )


def get_engine(request: Request) -> Engine:
    engine: Engine = request.app.state.engine
    return engine


def get_db_session(request: Request) -> Iterator[Session]:
    yield from session_scope(request.app.state.session_factory)


DbSession = Annotated[Session, Depends(get_db_session)]


def get_verified_identity(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
) -> VerifiedIdentity:
    if credentials is None:
        raise AuthenticationError()
    verifier: TokenVerifier = request.app.state.token_verifier
    try:
        return verifier.verify(credentials.credentials)
    except InvalidTokenError as exc:
        logger.info("access token rejected", extra={"reason": str(exc)})
        security.record_in_background(
            request.app.state.session_factory,
            "invalid_token",
            Severity.WARNING,
            context=request_context(request),
            reason=str(exc)[:100],
        )
        raise AuthenticationError(
            "The access token is invalid or has expired.", code="invalid_token"
        ) from None
    except SigningKeysUnavailableError:
        logger.exception("identity provider signing keys unavailable")
        raise ServiceUnavailableError("Sign-in is temporarily unavailable.") from None


Identity = Annotated[VerifiedIdentity, Depends(get_verified_identity)]


def get_current_user(request: Request, identity: Identity, session: DbSession) -> User:
    user = resolve_current_user(session, identity)
    if request.app.state.settings.effective_rate_limit_enabled:
        request.app.state.rate_limits.check_user(str(user.id), request.url.path, request.method)
    record_activity(
        session,
        user,
        identity,
        request.client.host if request.client else None,
        request.headers.get("user-agent"),
    )
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


SUPPORT_HEADER = "X-Support-Session"


def get_access(request: Request, user: CurrentUser, session: DbSession) -> AccessContext:
    """The caller's permissions. With the support-session header, staff get read-only access to
    that session's business: any request that isn't a read is refused, and every one is logged."""
    support_id = request.headers.get(SUPPORT_HEADER)
    if not support_id:
        access = resolve_access(session, user)
        business_id = access.business.id if access.business else None
        entitlements.require_active_plan(session, business_id, request.url.path)
        return access
    try:
        session_id = uuid.UUID(support_id)
    except ValueError:
        raise PermissionDeniedError(
            "Invalid support session.", code="support_session_invalid"
        ) from None
    access = resolve_support_access(session, user, session_id)
    record_support_request(session, access, request.method, request.url.path)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        raise PermissionDeniedError("Support sessions are read-only.", code="support_read_only")
    return access


Access = Annotated[AccessContext, Depends(get_access)]


def require_permission(permission: Permission) -> Any:
    """Route dependency: `access: Annotated[AccessContext, require_permission(Permission.X)]`.

    403 `permission_denied` without the permission; 409 `business_not_set_up` for a business
    permission before the account has a business.
    """

    def dependency(access: Access) -> AccessContext:
        access.require(permission)
        return access

    return Depends(dependency)


def require_super_admin(
    access: Annotated[AccessContext, require_permission(Permission.ADMIN_ACCESS)],
) -> User:
    return access.user


SuperAdmin = Annotated[User, Depends(require_super_admin)]


def get_current_business(
    access: Annotated[AccessContext, require_permission(Permission.BUSINESS_READ)],
) -> Business:
    if access.business is None:  # unreachable: BUSINESS_READ implies a business
        raise business_not_set_up()
    return access.business


CurrentBusiness = Annotated[Business, Depends(get_current_business)]


def require_feature(key: str) -> Any:
    """Router dependency: refuses the whole area while the super admin has it switched off
    (for everyone, or for this business)."""

    def dependency(access: Access, session: DbSession) -> None:
        business_id = access.business.id if access.business else None
        security.require_feature_enabled(session, key, business_id)  # the admin's kill-switch
        entitlements.require_feature(session, business_id, key)  # what the plan includes

    return Depends(dependency)


def get_managed_business(
    access: Annotated[AccessContext, require_permission(Permission.BUSINESS_MANAGE)],
) -> Business:
    if access.business is None:  # unreachable: BUSINESS_MANAGE implies a business
        raise business_not_set_up()
    return access.business


ManagedBusiness = Annotated[Business, Depends(get_managed_business)]
