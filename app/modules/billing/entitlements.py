"""The central entitlement service: what a business may use right now.

Every feature and every monthly allowance asks this module, nothing else. The answer is worked
out from the subscription and its plan each time (never cached), so a downgrade, a cancellation or
an expired period changes what the business can use on its very next request.

States
- `trial` / `active`: the subscribed plan applies.
- `grace`: a paid period ended or a payment failed; the plan keeps working until the grace period
  (platform setting `billing_grace_days`) is over. A trial that ends unpaid has no grace period.
- `expired`: no plan applies (the 15-day trial ended unpaid, the plan was cancelled, or the grace
  period is over). There is no lifetime free plan: the account is locked until the customer pays,
  except billing, settings, support and downloading their own data (see `LOCKED_OPEN_PATHS`).
- `complimentary`: free use for good (the super admin, and people on the Admins list).

Until the super admin turns on `billing_enforced`, nothing is blocked (everyone keeps full access);
plans, allowances and usage are still worked out and shown. Turn it on together with online
payments: a locked customer must be able to pay.
"""

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, PermissionDeniedError
from app.modules.assistant.models import UsageRecord
from app.modules.audit.models import AuditEvent
from app.modules.billing.models import ComplimentaryAccess, PlanFeature
from app.modules.businesses.models import Business
from app.modules.platform.models import Plan, Subscription, SubscriptionStatus
from app.modules.platform.service import setting
from app.modules.quick_entry.models import QuickEntryLog
from app.modules.users.models import PlatformRole, User

FREE_PLAN_CODE = "free"
EXPIRED_STATE = "expired"
# What a locked (expired) account can still use, under /api/v1: its account, paying, its settings,
# asking for help, and taking its own data with it.
LOCKED_OPEN_PATHS = (
    "/api/v1/users",
    "/api/v1/billing",
    "/api/v1/business",
    "/api/v1/reference",
    "/api/v1/support",
    "/api/v1/exports",
    "/api/v1/privacy",
    "/api/v1/platform",
)

# A trial gives everything for the first days; after that these features lock until the customer
# pays, while the rest of the app keeps working for the remaining trial days.
TRIAL_FULL_ACCESS_DAYS = 7
TRIAL_LOCKED_AFTER_FULL = ("scenarios", "ai_assistant")
# Allowances that renew every day instead of every month.
DAILY_LIMITS = frozenset({"ai_credits"})

# Features (on or off per plan) and monthly allowances (a number, or unlimited).
FEATURES: dict[str, str] = {
    "scenarios": "Scenarios & budgets",
    "imports": "Imports",
    "alerts": "Alerts",
    "sales_orders": "Sales orders",
    "ai_assistant": "AI assistant",
    "ai_quick_entry": "AI help in quick entry",
}
LIMITS: dict[str, str] = {
    "ai_credits": "AI credits a day",
    "reports": "Report exports a month",
    "team_members": "Team members",
}


@dataclass(frozen=True)
class Entitlements:
    plan_code: str
    plan_name: str
    state: str  # trial | active | grace | expired | complimentary
    enforced: bool
    features: dict[str, bool] = field(default_factory=dict)
    limits: dict[str, int | None] = field(default_factory=dict)  # None: unlimited
    grace_until: date | None = None
    subscription_id: uuid.UUID | None = None
    trial_day: int | None = None  # 1-based day of a running trial
    trial_full_access_until: date | None = None  # last day with every feature

    @property
    def locked(self) -> bool:
        """The trial or plan is over and billing is enforced: only paying etc. stays open."""
        return self.enforced and self.state == EXPIRED_STATE

    def allows(self, key: str) -> bool:
        return not self.enforced or self.features.get(key, False)

    def limit(self, key: str) -> int | None:
        return self.limits.get(key, 0)


def plan_entitlements(
    session: Session, plan: Plan | None
) -> tuple[dict[str, bool], dict[str, int | None]]:
    """Features and allowances of a plan. Anything the plan doesn't list is not included."""
    features = dict.fromkeys(FEATURES, False)
    limits: dict[str, int | None] = dict.fromkeys(LIMITS, 0)
    if plan is None:
        return features, limits
    for row in session.scalars(select(PlanFeature).where(PlanFeature.plan_id == plan.id)):
        if row.key in FEATURES:
            features[row.key] = row.enabled
        elif row.key in LIMITS:
            limits[row.key] = row.limit if row.enabled else 0
    return features, limits


def _effective(
    sub: Subscription | None, today: date, grace_days: int
) -> tuple[bool, str, date | None]:
    """(the subscribed plan applies, state, grace end)."""
    if sub is None or sub.status is SubscriptionStatus.CANCELLED:
        return False, "free", None
    ended = sub.current_period_end is not None and sub.current_period_end < today
    if sub.status is SubscriptionStatus.TRIAL:
        # An unpaid trial that has run out has no grace period.
        return (not ended), ("trial" if not ended else "free"), None
    if sub.status is SubscriptionStatus.ACTIVE and not ended:
        return True, "active", None
    if sub.status is SubscriptionStatus.ACTIVE and sub.cancel_at_period_end:
        return False, "free", None  # cancelled at period end, and that end has passed
    if sub.status is SubscriptionStatus.PAST_DUE and sub.trial_ends_at is not None:
        return False, "free", None  # a trial that ended unpaid
    # Active but period over, or past due: grace period.
    if sub.grace_until is not None:
        grace_end = sub.grace_until
    elif sub.current_period_end is not None:
        grace_end = sub.current_period_end + timedelta(days=grace_days)
    else:
        grace_end = today - timedelta(days=1)
    return (today <= grace_end), ("grace" if today <= grace_end else "free"), grace_end


def has_complimentary_access(session: Session, business_id: uuid.UUID | None) -> bool:
    """True when the business's owner uses ProfitPal free for good: the super admin (the
    developer), or someone the super admin chose in the Admins list."""
    if business_id is None:
        return False
    owner = session.execute(
        select(User.email, User.platform_role, User.email_verified)
        .join(Business, Business.owner_user_id == User.id)
        .where(Business.id == business_id)
    ).first()
    if owner is None:
        return False
    if owner.platform_role is PlatformRole.SUPER_ADMIN:
        return True
    if not owner.email_verified:
        return False  # an email address nobody has confirmed can't claim free use
    return (
        session.scalar(
            select(ComplimentaryAccess.id).where(
                func.lower(ComplimentaryAccess.email) == owner.email.lower()
            )
        )
        is not None
    )


_CACHE = "entitlements"


@event.listens_for(Session, "after_flush")
@event.listens_for(Session, "after_commit")
@event.listens_for(Session, "after_rollback")
def _forget(session: Session, *_: Any) -> None:
    session.info.pop(_CACHE, None)


def resolve(
    session: Session, business_id: uuid.UUID | None, today: date | None = None
) -> Entitlements:
    """What this business may use right now (looked up once per request, then remembered until
    something is written)."""
    cache: dict[tuple[uuid.UUID | None, date | None], Entitlements] = session.info.setdefault(
        _CACHE, {}
    )
    key = (business_id, today)
    if key not in cache:
        cache[key] = _resolve(session, business_id, today)
    return cache[key]


def _resolve(
    session: Session, business_id: uuid.UUID | None, today: date | None = None
) -> Entitlements:
    today = today or datetime.now(UTC).date()
    enforced = bool(setting(session, "billing_enforced"))
    sub = (
        session.scalar(select(Subscription).where(Subscription.business_id == business_id))
        if business_id
        else None
    )
    if has_complimentary_access(session, business_id):
        pro = session.scalar(select(Plan).where(Plan.code == "pro"))
        features, limits = plan_entitlements(session, pro)
        return Entitlements(
            plan_code=pro.code if pro else FREE_PLAN_CODE,
            plan_name=pro.name if pro else "Free",
            state="complimentary",
            enforced=enforced,
            features=features,
            limits=limits,
            subscription_id=sub.id if sub else None,
        )
    subscribed, state, grace_end = _effective(
        sub, today, int(setting(session, "billing_grace_days"))
    )
    plan = session.get(Plan, sub.plan_id) if subscribed and sub is not None else None
    if plan is None or plan.code == FREE_PLAN_CODE:
        # No lifetime free plan (an old Free subscription counts as none): nothing is included
        # until the customer pays.
        return Entitlements(
            plan_code="none",
            plan_name="No plan",
            state=EXPIRED_STATE,
            enforced=enforced,
            features=dict.fromkeys(FEATURES, False),
            limits=dict.fromkeys(LIMITS, 0),
            subscription_id=sub.id if sub else None,
        )
    features, limits = plan_entitlements(session, plan)
    trial_day: int | None = None
    full_until: date | None = None
    if state == "trial" and subscribed and sub is not None:
        started = sub.created_at.astimezone(UTC).date()
        trial_day = (today - started).days + 1
        full_until = started + timedelta(days=TRIAL_FULL_ACCESS_DAYS - 1)
        if trial_day > TRIAL_FULL_ACCESS_DAYS:
            for key in TRIAL_LOCKED_AFTER_FULL:
                features[key] = False
    return Entitlements(
        plan_code=plan.code,
        plan_name=plan.name,
        state=state,
        enforced=enforced,
        features=features,
        limits=limits,
        grace_until=grace_end if state == "grace" else None,
        subscription_id=sub.id if sub else None,
        trial_day=trial_day,
        trial_full_access_until=full_until,
    )


# --- Usage metering ---


def _local_start(day: date, timezone: ZoneInfo) -> datetime:
    """Midnight at the start of `day` in the business's time zone, as an instant."""
    return datetime(day.year, day.month, day.day, tzinfo=timezone).astimezone(UTC)


def usage(session: Session, business: Business, today: date | None = None) -> dict[str, int]:
    """Use of each allowance: today's for AI credits, this month's for the rest.

    AI credits: assistant questions plus quick-entry notes that used the AI.
    Reports: exports of data (the full "download everything" export is never counted: customers
    can always take their own data).
    Team members: the owner (a business has no other members yet).
    """
    timezone = ZoneInfo(business.profile.timezone) if business.profile else ZoneInfo("UTC")
    local_day = today or datetime.now(timezone).date()
    start = _local_start(local_day.replace(day=1), timezone)
    day = _local_start(local_day, timezone)
    asks = session.scalar(
        select(func.count()).where(
            UsageRecord.business_id == business.id, UsageRecord.created_at >= day
        )
    )
    ai_notes = session.scalar(
        select(func.count()).where(
            QuickEntryLog.business_id == business.id,
            QuickEntryLog.used_ai.is_(True),
            QuickEntryLog.created_at >= day,
        )
    )
    exports = session.scalar(
        select(func.count()).where(
            AuditEvent.business_id == business.id,
            AuditEvent.entity_type == "export",
            AuditEvent.action == "exported",
            AuditEvent.created_at >= start,
            AuditEvent.after["what"].astext != "everything",
        )
    )
    return {"ai_credits": (asks or 0) + (ai_notes or 0), "reports": exports or 0, "team_members": 1}


# --- Checks ---


def require_active_plan(session: Session, business_id: uuid.UUID | None, path: str) -> None:
    """Refuses everything but `LOCKED_OPEN_PATHS` while the account is locked (trial over)."""
    if business_id is None or path.startswith(LOCKED_OPEN_PATHS):
        return
    if resolve(session, business_id).locked:
        raise PermissionDeniedError(
            "Your free trial has ended. Choose the Pro plan to keep using Profit Pal: "
            "your data is safe and waiting.",
            code="subscription_required",
        )


def require_feature(session: Session, business_id: uuid.UUID | None, key: str) -> None:
    ent = resolve(session, business_id)
    if not ent.allows(key):
        raise PermissionDeniedError(
            f"{FEATURES[key]} isn't included in the {ent.plan_name} plan. Upgrade to use it.",
            code="feature_locked",
        )


def limit_reached(session: Session, business: Business, key: str) -> str | None:
    """A message when the monthly allowance is used up (and limits are enforced), else None."""
    ent = resolve(session, business.id)
    if not ent.enforced:
        return None
    limit = ent.limit(key)
    if limit is None or usage(session, business)[key] < limit:
        return None
    return (
        f"The {ent.plan_name} plan includes {limit} {LIMITS[key].lower()}, and they're used up. "
        f"They renew {'tomorrow' if key in DAILY_LIMITS else 'next month'}, or upgrade for more."
    )


def check_limit(session: Session, business: Business, key: str) -> None:
    message = limit_reached(session, business, key)
    if message:
        raise ConflictError(message, code="plan_limit")


def summary(session: Session, business: Business) -> dict[str, Any]:
    """Everything the app needs to show plan state and lock features."""
    ent = resolve(session, business.id)
    used = usage(session, business)
    return {
        "plan": {"code": ent.plan_code, "name": ent.plan_name},
        "state": ent.state,
        "enforced": ent.enforced,
        "locked": ent.locked,
        "graceUntil": ent.grace_until.isoformat() if ent.grace_until else None,
        "trialDay": ent.trial_day,
        "trialFullAccessUntil": (
            ent.trial_full_access_until.isoformat() if ent.trial_full_access_until else None
        ),
        "features": {
            key: {"label": label, "allowed": ent.allows(key)} for key, label in FEATURES.items()
        },
        "limits": {
            key: {"label": label, "limit": ent.limit(key), "used": used[key]}
            for key, label in LIMITS.items()
        },
    }
