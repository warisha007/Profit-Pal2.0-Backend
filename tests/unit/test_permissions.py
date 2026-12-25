import uuid

import pytest

from app.core.exceptions import ConflictError, PermissionDeniedError
from app.modules.access.permissions import (
    BUSINESS_PERMISSIONS,
    PLATFORM_ROLE_PERMISSIONS,
    BusinessRole,
    Permission,
)
from app.modules.access.service import AccessContext, business_role_for
from app.modules.businesses.models import Business, BusinessType
from app.modules.users.models import PlatformRole, User

# Every account may create its one business.
ACCOUNT = {Permission.ACCOUNT_READ, Permission.ACCOUNT_UPDATE, Permission.BUSINESS_CREATE}
BUSINESS = {Permission.BUSINESS_READ, Permission.BUSINESS_MANAGE}


def _user(role: PlatformRole = PlatformRole.USER) -> User:
    return User(id=uuid.uuid4(), auth_subject="s", email="a@example.com", platform_role=role)


def _business(owner: User) -> Business:
    return Business(
        id=uuid.uuid4(), owner_user_id=owner.id, name="B", business_type=BusinessType.PRODUCT
    )


def _context(user: User, business: Business | None) -> AccessContext:
    role = business_role_for(user, business)
    permissions = PLATFORM_ROLE_PERMISSIONS[user.platform_role]
    if role is BusinessRole.OWNER:
        permissions |= BUSINESS_PERMISSIONS
    return AccessContext(user=user, business=business, business_role=role, permissions=permissions)


def test_every_platform_role_has_permissions() -> None:
    assert set(PLATFORM_ROLE_PERMISSIONS) == set(PlatformRole)


def test_user_gets_account_and_create_permissions_only() -> None:
    assert PLATFORM_ROLE_PERMISSIONS[PlatformRole.USER] == ACCOUNT


def test_platform_staff_matrix() -> None:
    staff = {PlatformRole.SUPER_ADMIN, PlatformRole.ADMIN, PlatformRole.SUPPORT}
    for role in staff:
        assert Permission.ADMIN_ACCESS in PLATFORM_ROLE_PERMISSIONS[role]
        # No role gives access to a business's data: that needs a support session.
        assert not PLATFORM_ROLE_PERMISSIONS[role] & {
            Permission.BUSINESS_READ,
            Permission.BUSINESS_MANAGE,
        }
    assert Permission.ADMIN_ACCESS not in PLATFORM_ROLE_PERMISSIONS[PlatformRole.USER]
    only_super = {Permission.STAFF_MANAGE, Permission.SETTINGS_MANAGE}
    assert only_super <= PLATFORM_ROLE_PERMISSIONS[PlatformRole.SUPER_ADMIN]
    assert not only_super & PLATFORM_ROLE_PERMISSIONS[PlatformRole.ADMIN]
    support = PLATFORM_ROLE_PERMISSIONS[PlatformRole.SUPPORT]
    assert not support & {Permission.USERS_MANAGE, Permission.BILLING_MANAGE, Permission.AUDIT_VIEW}


def test_owner_of_business_gets_owner_role() -> None:
    user = _user()
    assert business_role_for(user, _business(user)) is BusinessRole.OWNER


def test_no_business_role_without_business_or_for_someone_elses() -> None:
    user = _user()
    assert business_role_for(user, None) is None
    assert business_role_for(user, _business(_user())) is None


def test_require_passes_for_granted_permission() -> None:
    user = _user()
    _context(user, _business(user)).require(Permission.BUSINESS_MANAGE)


def test_require_denies_missing_permission() -> None:
    user = _user()
    with pytest.raises(PermissionDeniedError):
        _context(user, _business(user)).require(Permission.ADMIN_ACCESS)


def test_business_permission_without_business_asks_for_setup() -> None:
    with pytest.raises(ConflictError) as raised:
        _context(_user(), None).require(Permission.BUSINESS_READ)
    assert raised.value.error_code == "business_not_set_up"
