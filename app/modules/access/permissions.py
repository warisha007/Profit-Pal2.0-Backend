"""Roles and permissions (RBAC).

Two role scopes grant permissions:
- platform role (`users.platform_role`): `user` or `super_admin`;
- business role: `owner`, derived from owning the business (one account = one business,
  no team members), so it needs no table. New business roles extend `BusinessRole`.

Each module adds its own permissions here when it is built. Routes require a permission,
never a role, so changing what a role may do is a one-line change in this file.
"""

from enum import StrEnum

from app.modules.users.models import PlatformRole


class Permission(StrEnum):
    ACCOUNT_READ = "account.read"
    ACCOUNT_UPDATE = "account.update"
    BUSINESS_CREATE = "business.create"
    BUSINESS_READ = "business.read"
    BUSINESS_MANAGE = "business.manage"
    ADMIN_ACCESS = "admin.access"  # any platform staff: the admin area
    PLATFORM_VIEW = "platform.view"  # overview, users and businesses (no financial data)
    USERS_MANAGE = "users.manage"  # deactivate, suspend, reactivate, delete accounts
    STAFF_MANAGE = "staff.manage"  # make users admin or support
    SUPPORT_SESSION = "support.session"  # start read-only support sessions
    BILLING_VIEW = "billing.view"
    BILLING_MANAGE = "billing.manage"  # plans, subscriptions, payments, refunds
    AUDIT_VIEW = "audit.view"
    SETTINGS_MANAGE = "settings.manage"


class BusinessRole(StrEnum):
    OWNER = "owner"


_STAFF = frozenset(
    {
        Permission.ACCOUNT_READ,
        Permission.ACCOUNT_UPDATE,
        Permission.BUSINESS_CREATE,
        Permission.ADMIN_ACCESS,
    }
)

PLATFORM_ROLE_PERMISSIONS: dict[PlatformRole, frozenset[Permission]] = {
    PlatformRole.USER: frozenset(
        {Permission.ACCOUNT_READ, Permission.ACCOUNT_UPDATE, Permission.BUSINESS_CREATE}
    ),
    # The permission matrix (section 21). Staff never get business permissions from their role:
    # seeing a workspace needs a support session, which grants read-only access to that one.
    PlatformRole.SUPPORT: _STAFF
    | frozenset({Permission.PLATFORM_VIEW, Permission.SUPPORT_SESSION, Permission.BILLING_VIEW}),
    PlatformRole.ADMIN: _STAFF
    | frozenset(
        {
            Permission.PLATFORM_VIEW,
            Permission.USERS_MANAGE,
            Permission.SUPPORT_SESSION,
            Permission.BILLING_VIEW,
            Permission.BILLING_MANAGE,
            Permission.AUDIT_VIEW,
        }
    ),
    PlatformRole.SUPER_ADMIN: _STAFF
    | frozenset(
        {
            Permission.PLATFORM_VIEW,
            Permission.USERS_MANAGE,
            Permission.STAFF_MANAGE,
            Permission.SUPPORT_SESSION,
            Permission.BILLING_VIEW,
            Permission.BILLING_MANAGE,
            Permission.AUDIT_VIEW,
            Permission.SETTINGS_MANAGE,
        }
    ),
}

BUSINESS_ROLE_PERMISSIONS: dict[BusinessRole, frozenset[Permission]] = {
    BusinessRole.OWNER: frozenset({Permission.BUSINESS_READ, Permission.BUSINESS_MANAGE}),
}

# Permissions that only make sense inside a business. Without one, the caller is asked to set
# up their business (409) instead of being told they lack access (403).
BUSINESS_PERMISSIONS: frozenset[Permission] = frozenset().union(*BUSINESS_ROLE_PERMISSIONS.values())
