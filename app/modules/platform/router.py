"""Super Admin platform API. Staff see accounts, plans and payments; never a business's own
records, except through a read-only, time-limited, logged support session."""

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import Field
from sqlalchemy import case, func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.api.dependencies import (
    Access,
    CurrentUser,
    DbSession,
    request_context,
    require_permission,
)
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.modules.access.permissions import Permission
from app.modules.access.service import AccessContext
from app.modules.activity.models import ActivityDay, LoginEvent
from app.modules.billing import service as payments
from app.modules.billing.providers.base import ProviderError, ProviderNotReadyError
from app.modules.businesses.models import Business, BusinessProfile
from app.modules.platform import analytics, billing, service
from app.modules.platform.guard import admin_guard, client_ip
from app.modules.platform.models import (
    AccountStatusChange,
    AdminAction,
    BillingInterval,
    Payment,
    PaymentStatus,
    Plan,
    PlatformSetting,
    Subscription,
    SubscriptionEvent,
    SubscriptionStatus,
    SupportSession,
)
from app.modules.security import service as security
from app.modules.security.models import Severity
from app.modules.users.models import AccountStatus, PlatformRole, User
from app.shared.money import AmountInput, check_amount, format_amount
from app.shared.schemas import ApiSchema, RequestSchema
from app.shared.text import PrintableText

# Every /admin route also passes the guard: rate limit, staff only, IP allow-list, recent sign-in.
router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(admin_guard)])
# Platform-wide information any signed-in account may read.
public_router = APIRouter(prefix="/platform", tags=["platform"])


View = Annotated[AccessContext, require_permission(Permission.PLATFORM_VIEW)]
ManageUsers = Annotated[AccessContext, require_permission(Permission.USERS_MANAGE)]
ManageStaff = Annotated[AccessContext, require_permission(Permission.STAFF_MANAGE)]
Support = Annotated[AccessContext, require_permission(Permission.SUPPORT_SESSION)]
BillingView = Annotated[AccessContext, require_permission(Permission.BILLING_VIEW)]
BillingManage = Annotated[AccessContext, require_permission(Permission.BILLING_MANAGE)]
AuditView = Annotated[AccessContext, require_permission(Permission.AUDIT_VIEW)]
SettingsManage = Annotated[AccessContext, require_permission(Permission.SETTINGS_MANAGE)]
Reason = Annotated[PrintableText, Field(min_length=5, max_length=500)]


# --- Overview & revenue -----------------------------------------------------------------


class Overview(ApiSchema):
    users: dict[str, int]  # by status
    staff: dict[str, int]  # by role
    businesses: int
    signups_30_days: int
    subscriptions: dict[str, int]  # by status
    monthly_recurring_revenue: dict[str, str]  # currency -> amount (active subscriptions)
    revenue_by_month: list[dict[str, str]]  # last 12 months of payments, net of refunds
    active_support_sessions: int
    total_users: int  # every account except deleted ones
    active_now: int  # used ProfitPal in the last 15 minutes
    daily_active: int  # distinct accounts active today / last 7 days / last 30 days (UTC)
    weekly_active: int
    monthly_active: int
    signups_today: int
    signups_7_days: int
    sign_ins_7_days: int
    annual_recurring_revenue: dict[str, str]  # MRR x 12
    total_revenue: dict[str, str]  # all payments ever, net of refunds
    revenue_30_days: dict[str, str]
    cancelled_30_days: int
    churn_rate_30_days: str | None  # % of subscriptions that cancelled in the last 30 days
    activity_by_day: list[dict[str, Any]]  # last 30 days: active accounts and sign-ups per day


@router.get("/overview", response_model=Overview, summary="Platform overview and revenue")
def overview(access: View, session: DbSession) -> Overview:
    now = datetime.now(UTC)
    users = dict(
        session.execute(select(User.status, func.count()).group_by(User.status)).tuples().all()
    )
    staff = dict(
        session.execute(
            select(User.platform_role, func.count())
            .where(User.platform_role != PlatformRole.USER)
            .group_by(User.platform_role)
        )
        .tuples()
        .all()
    )
    subs = dict(
        session.execute(select(Subscription.status, func.count()).group_by(Subscription.status))
        .tuples()
        .all()
    )
    billing.sync(session, now.date())
    monthly = case(
        (Subscription.interval == BillingInterval.YEARLY, Plan.yearly_price / 12),
        else_=Plan.monthly_price,
    )
    mrr = (
        session.execute(
            select(Plan.currency, func.sum(monthly))
            .join(Subscription, Subscription.plan_id == Plan.id)
            .where(Subscription.status == SubscriptionStatus.ACTIVE)
            .group_by(Plan.currency)
        )
        .tuples()
        .all()
    )
    month = func.date_trunc("month", Payment.paid_on)
    revenue = session.execute(
        select(month, Payment.currency, func.sum(Payment.amount - Payment.refunded_amount))
        .where(Payment.paid_on >= (now - timedelta(days=366)).date())
        .group_by(month, Payment.currency)
        .order_by(month)
    ).all()
    today = now.date()
    active_days = dict(
        session.execute(
            select(ActivityDay.day, func.count())
            .where(ActivityDay.day > today - timedelta(days=30))
            .group_by(ActivityDay.day)
        )
        .tuples()
        .all()
    )
    signup_days = dict(
        session.execute(
            select(func.date(User.created_at), func.count())
            .where(User.created_at >= now - timedelta(days=30))
            .group_by(func.date(User.created_at))
        )
        .tuples()
        .all()
    )

    def distinct_active(days: int) -> int:
        return (
            session.scalar(
                select(func.count(func.distinct(ActivityDay.user_id))).where(
                    ActivityDay.day > today - timedelta(days=days)
                )
            )
            or 0
        )

    def money_by_currency(query: Any) -> dict[str, str]:
        return {c: format_amount(a, c) for c, a in session.execute(query).tuples().all()}

    net = func.sum(Payment.amount - Payment.refunded_amount)
    cancelled_30, churn_rate = analytics.churn_30_days(session, now)
    return Overview(
        total_users=sum(v for k, v in users.items() if k is not AccountStatus.DELETED),
        active_now=session.scalar(
            select(func.count()).where(User.last_seen_at >= now - timedelta(minutes=15))
        )
        or 0,
        daily_active=distinct_active(1),
        weekly_active=distinct_active(7),
        monthly_active=distinct_active(30),
        signups_today=signup_days.get(today, 0),
        signups_7_days=session.scalar(
            select(func.count()).where(User.created_at >= now - timedelta(days=7))
        )
        or 0,
        sign_ins_7_days=session.scalar(
            select(func.count()).where(LoginEvent.signed_in_at >= now - timedelta(days=7))
        )
        or 0,
        annual_recurring_revenue={c: format_amount(a * 12, c) for c, a in mrr},
        total_revenue=money_by_currency(select(Payment.currency, net).group_by(Payment.currency)),
        revenue_30_days=money_by_currency(
            select(Payment.currency, net)
            .where(Payment.paid_on > today - timedelta(days=30))
            .group_by(Payment.currency)
        ),
        cancelled_30_days=cancelled_30,
        churn_rate_30_days=churn_rate,
        activity_by_day=[
            {
                "day": (d := today - timedelta(days=offset)).isoformat(),
                "active": active_days.get(d, 0),
                "signups": signup_days.get(d, 0),
            }
            for offset in range(29, -1, -1)
        ],
        users={k.value: v for k, v in users.items()},
        staff={k.value: v for k, v in staff.items()},
        businesses=session.scalar(select(func.count()).select_from(Business)) or 0,
        signups_30_days=session.scalar(
            select(func.count()).where(User.created_at >= now - timedelta(days=30))
        )
        or 0,
        subscriptions={k.value: v for k, v in subs.items()},
        monthly_recurring_revenue={c: format_amount(a, c) for c, a in mrr},
        revenue_by_month=[
            {"month": m.strftime("%Y-%m"), "currency": c, "amount": format_amount(a, c)}
            for m, c, a in revenue
        ],
        active_support_sessions=session.scalar(
            select(func.count()).where(
                SupportSession.ended_at.is_(None), SupportSession.expires_at > now
            )
        )
        or 0,
    )


# --- Users --------------------------------------------------------------------------------


class UserRow(ApiSchema):
    id: uuid.UUID
    email: str
    display_name: str | None
    platform_role: PlatformRole
    status: AccountStatus
    business_id: uuid.UUID | None
    business_name: str | None
    created_at: datetime
    last_login_at: datetime | None
    last_seen_at: datetime | None


class UserProfile(UserRow):
    history: list[dict[str, Any]]
    subscription: dict[str, Any] | None


def _row(user: User, business: Business | None) -> UserRow:
    return UserRow(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        platform_role=user.platform_role,
        status=user.status,
        business_id=business.id if business else None,
        business_name=business.name if business else None,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
        last_seen_at=user.last_seen_at,
    )


@router.get("/users", summary="Accounts (no financial data)")
def list_users(
    access: View,
    session: DbSession,
    q: Annotated[str | None, Query(max_length=100)] = None,
    status_filter: Annotated[AccountStatus | None, Query(alias="status")] = None,
    role: PlatformRole | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    query = select(User, Business).outerjoin(Business, Business.owner_user_id == User.id)
    if q:
        pattern = f"%{q.strip().lower().replace('%', '').replace('_', '')}%"
        query = query.where(
            or_(
                User.email.ilike(pattern),
                User.display_name.ilike(pattern),
                Business.name.ilike(pattern),
            )
        )
    if status_filter:
        query = query.where(User.status == status_filter)
    if role:
        query = query.where(User.platform_role == role)
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = (
        session.execute(query.order_by(User.created_at.desc()).limit(limit).offset(offset))
        .tuples()
        .all()
    )
    return {
        "items": [_row(u, b).model_dump(by_alias=True, mode="json") for u, b in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def _user(session: DbSession, user_id: uuid.UUID) -> User:
    user = session.get(User, user_id)
    if user is None:
        raise NotFoundError("User not found.")
    return user


@router.get(
    "/users/{user_id}",
    response_model=UserProfile,
    summary="An account's profile and status history",
)
def user_profile(user_id: uuid.UUID, access: View, session: DbSession) -> UserProfile:
    user = _user(session, user_id)
    business = session.scalar(select(Business).where(Business.owner_user_id == user.id))
    history = session.scalars(
        select(AccountStatusChange)
        .where(AccountStatusChange.user_id == user.id)
        .order_by(AccountStatusChange.created_at.desc())
    )
    sub = (
        session.scalar(select(Subscription).where(Subscription.business_id == business.id))
        if business
        else None
    )
    plan = session.get(Plan, sub.plan_id) if sub else None
    service.audit(session, access.user, "user_viewed", "user", user.id)
    session.commit()
    return UserProfile(
        **_row(user, business).model_dump(),
        history=[
            {
                "from": h.from_status,
                "to": h.to_status,
                "reason": h.reason,
                "at": h.created_at.isoformat(),
            }
            for h in history
        ],
        subscription=None
        if sub is None or plan is None
        else {
            "plan": plan.name,
            "status": sub.status.value,
            "currentPeriodEnd": sub.current_period_end.isoformat()
            if sub.current_period_end
            else None,
        },
    )


def _sign_in(event: LoginEvent, email: str | None = None) -> dict[str, Any]:
    return {
        "id": str(event.id),
        "userId": str(event.user_id),
        **({"email": email} if email is not None else {}),
        "at": event.signed_in_at.isoformat(),
        "method": event.method,
        "ip": event.ip,
        "userAgent": event.user_agent,
    }


@router.get("/users/{user_id}/activity", summary="An account's sign-ins and active days")
def user_activity(user_id: uuid.UUID, access: View, session: DbSession) -> dict[str, Any]:
    user = _user(session, user_id)
    today = datetime.now(UTC).date()
    days = session.scalars(
        select(ActivityDay.day)
        .where(ActivityDay.user_id == user.id, ActivityDay.day > today - timedelta(days=30))
        .order_by(ActivityDay.day)
    ).all()
    sign_ins = session.scalars(
        select(LoginEvent)
        .where(LoginEvent.user_id == user.id)
        .order_by(LoginEvent.signed_in_at.desc())
        .limit(50)
    ).all()
    service.audit(session, access.user, "user_activity_viewed", "user", user.id)
    session.commit()
    return {
        "lastLoginAt": user.last_login_at.isoformat() if user.last_login_at else None,
        "lastSeenAt": user.last_seen_at.isoformat() if user.last_seen_at else None,
        "activeDays30": len(days),
        "activeDays": [d.isoformat() for d in days],
        "signIns": [_sign_in(e) for e in sign_ins],
    }


@router.get("/sign-ins", summary="Sign-in history across the platform (security review)")
def sign_ins(
    access: AuditView,
    session: DbSession,
    user_id: Annotated[uuid.UUID | None, Query(alias="userId")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[dict[str, Any]]:
    query = (
        select(LoginEvent, User.email)
        .join(User, User.id == LoginEvent.user_id)
        .order_by(LoginEvent.signed_in_at.desc())
        .limit(limit)
    )
    if user_id:
        query = query.where(LoginEvent.user_id == user_id)
    return [_sign_in(e, email) for e, email in session.execute(query).tuples().all()]


_STARTED = datetime.now(UTC)


@router.get("/analytics", summary="Growth, retention, feature usage, conversion and revenue")
def platform_analytics(access: View, session: DbSession) -> dict[str, Any]:
    now = datetime.now(UTC)
    billing.sync(session, now.date())
    return analytics.report(session, now)


@router.get("/system-status", summary="Health of the database, sign-in and AI configuration")
def system_status(request: Request, access: View, session: DbSession) -> dict[str, Any]:
    settings = request.app.state.settings
    began = datetime.now(UTC)
    try:
        session.execute(select(1))
        revision = session.execute(text("SELECT version_num FROM alembic_version")).scalar()
        size = session.execute(text("SELECT pg_database_size(current_database())")).scalar()
        database: dict[str, Any] = {
            "ok": True,
            "latencyMs": round((datetime.now(UTC) - began).total_seconds() * 1000, 1),
            "schemaVersion": revision,
            "sizeMb": round((size or 0) / 1_048_576, 1),
        }
    except SQLAlchemyError:
        session.rollback()
        database = {"ok": False}
    providers = [
        name
        for name in settings.ai_provider_order
        if getattr(settings, f"ai_{name}_api_key", None) is not None
    ]
    return {
        "database": database,
        "signIn": {"ok": True, "keys": "remote" if settings.auth_jwks_url else "local file"},
        "ai": {"ok": bool(providers), "providers": providers},
        "environment": settings.environment.value,
        "startedAt": _STARTED.isoformat(),
        "checkedAt": datetime.now(UTC).isoformat(),
    }


class StatusRequest(RequestSchema):
    status: AccountStatus
    reason: Reason


@router.post(
    "/users/{user_id}/status",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Deactivate, suspend, reactivate or delete an account",
)
def set_status(
    user_id: uuid.UUID, body: StatusRequest, access: ManageUsers, session: DbSession
) -> None:
    service.change_status(session, access.user, _user(session, user_id), body.status, body.reason)


class RoleRequest(RequestSchema):
    role: PlatformRole


@router.put(
    "/users/{user_id}/role",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Make an account admin, support or a normal user",
)
def set_role(
    user_id: uuid.UUID, body: RoleRequest, access: ManageStaff, session: DbSession
) -> None:
    service.change_role(session, access.user, _user(session, user_id), body.role)


# --- Businesses and support sessions ----------------------------------------------------


@router.get("/businesses", summary="Businesses (name, type, owner; never their records)")
def list_businesses(
    access: View, session: DbSession, q: Annotated[str | None, Query(max_length=100)] = None
) -> list[dict[str, Any]]:
    query = (
        select(Business, User.email, BusinessProfile.base_currency)
        .join(User, User.id == Business.owner_user_id)
        .outerjoin(BusinessProfile, BusinessProfile.business_id == Business.id)
    )
    if q:
        pattern = f"%{q.strip().replace('%', '')}%"
        query = query.where(or_(Business.name.ilike(pattern), User.email.ilike(pattern)))
    rows = session.execute(query.order_by(Business.created_at.desc()).limit(100)).tuples().all()
    return [
        {
            "id": str(b.id),
            "name": b.name,
            "businessType": b.business_type.value,
            "ownerEmail": email,
            "currency": currency,
            "createdAt": b.created_at.isoformat(),
        }
        for b, email, currency in rows
    ]


class SupportRequest(RequestSchema):
    business_id: uuid.UUID
    reason: Reason
    minutes: int = Field(default=service.DEFAULT_SUPPORT_MINUTES, ge=5, le=240)


class SupportResponse(ApiSchema):
    id: uuid.UUID
    business_id: uuid.UUID
    business_name: str
    reason: str
    started_at: datetime
    expires_at: datetime
    ended_at: datetime | None
    admin_email: str


def _support(session: DbSession, s: SupportSession) -> SupportResponse:
    business = session.get(Business, s.business_id)
    admin = session.get(User, s.admin_id)
    return SupportResponse(
        id=s.id,
        business_id=s.business_id,
        business_name=business.name if business else "",
        reason=s.reason,
        started_at=s.started_at,
        expires_at=s.expires_at,
        ended_at=s.ended_at,
        admin_email=admin.email if admin else "",
    )


@router.post(
    "/support-sessions",
    status_code=status.HTTP_201_CREATED,
    response_model=SupportResponse,
    summary="Start a read-only support session",
)
def start_support(body: SupportRequest, access: Support, session: DbSession) -> SupportResponse:
    return _support(
        session,
        service.start_support(session, access.user, body.business_id, body.reason, body.minutes),
    )


@router.post(
    "/support-sessions/{session_id}/end",
    response_model=SupportResponse,
    summary="End a support session",
)
def end_support(session_id: uuid.UUID, access: Access, session: DbSession) -> SupportResponse:
    support = session.get(SupportSession, session_id)
    if support is None:
        raise NotFoundError("Support session not found.")
    service.end_support(session, access.user, support)
    return _support(session, support)


@router.get(
    "/support-sessions", response_model=list[SupportResponse], summary="Recent support sessions"
)
def list_support(access: Support, session: DbSession) -> list[SupportResponse]:
    query = select(SupportSession).order_by(SupportSession.started_at.desc()).limit(50)
    if access.user.platform_role is not PlatformRole.SUPER_ADMIN:
        query = query.where(SupportSession.admin_id == access.user.id)
    return [_support(session, s) for s in session.scalars(query)]


# --- Plans, subscriptions, payments -----------------------------------------------------


class PlanRequest(RequestSchema):
    code: Annotated[str, Field(pattern=r"^[a-z0-9_-]{2,40}$")]
    name: Annotated[PrintableText, Field(min_length=2, max_length=80)]
    monthly_price: AmountInput = Field(ge=0)
    yearly_price: AmountInput | None = Field(default=None, ge=0)
    trial_days: int = Field(default=14, ge=0, le=90)
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    features: list[Annotated[PrintableText, Field(min_length=1, max_length=120)]] = Field(
        default_factory=list, max_length=30
    )
    active: bool = True


def _check_prices(body: PlanRequest) -> None:
    check_amount(body.monthly_price, body.currency, "monthlyPrice")
    if body.yearly_price is not None:
        check_amount(body.yearly_price, body.currency, "yearlyPrice")


def _plan(p: Plan) -> dict[str, Any]:
    return {
        "id": str(p.id),
        "code": p.code,
        "name": p.name,
        "monthlyPrice": format_amount(p.monthly_price, p.currency),
        "yearlyPrice": None
        if p.yearly_price is None
        else format_amount(p.yearly_price, p.currency),
        "trialDays": p.trial_days,
        "currency": p.currency,
        "features": p.features,
        "active": p.active,
    }


@router.get("/plans", summary="Plans")
def list_plans(access: BillingView, session: DbSession) -> list[dict[str, Any]]:
    return [_plan(p) for p in session.scalars(select(Plan).order_by(Plan.monthly_price))]


@router.post("/plans", status_code=status.HTTP_201_CREATED, summary="Add a plan")
def create_plan(body: PlanRequest, access: BillingManage, session: DbSession) -> dict[str, Any]:
    _check_prices(body)
    if session.scalar(select(Plan.id).where(Plan.code == body.code)):
        raise ConflictError("A plan with this code exists.", code="plan_exists")
    plan = Plan(**body.model_dump())
    session.add(plan)
    session.flush()
    service.audit(session, access.user, "plan_created", "plan", plan.id, code=plan.code)
    session.commit()
    return _plan(plan)


@router.put("/plans/{plan_id}", summary="Change a plan")
def update_plan(
    plan_id: uuid.UUID, body: PlanRequest, access: BillingManage, session: DbSession
) -> dict[str, Any]:
    plan = session.get(Plan, plan_id)
    if plan is None:
        raise NotFoundError("Plan not found.")
    _check_prices(body)
    for key, value in body.model_dump().items():
        setattr(plan, key, value)
    service.audit(session, access.user, "plan_updated", "plan", plan.id, code=plan.code)
    session.commit()
    return _plan(plan)


class SubscriptionRequest(RequestSchema):
    plan_id: uuid.UUID
    status: SubscriptionStatus
    current_period_end: date | None = None


def _today() -> date:
    return datetime.now(UTC).date()


def _subscription(
    sub: Subscription, business: str, plan: Plan, owner: str | None
) -> dict[str, Any]:
    return {
        "id": str(sub.id),
        "businessId": str(sub.business_id),
        "businessName": business,
        "ownerEmail": owner,
        "planId": str(plan.id),
        "plan": plan.name,
        "interval": sub.interval.value,
        "price": format_amount(billing.price(plan, sub.interval), plan.currency)
        if sub.interval is BillingInterval.MONTHLY or plan.yearly_price is not None
        else None,
        "currency": plan.currency,
        "status": sub.status.value,
        "currentPeriodEnd": sub.current_period_end.isoformat() if sub.current_period_end else None,
        "trialEndsAt": sub.trial_ends_at.isoformat() if sub.trial_ends_at else None,
        "cancelAtPeriodEnd": sub.cancel_at_period_end,
        "cancelledAt": sub.cancelled_at.isoformat() if sub.cancelled_at else None,
        "startedAt": sub.created_at.isoformat(),
    }


def _subscription_by_id(session: DbSession, sub: Subscription) -> dict[str, Any]:
    business = session.get(Business, sub.business_id)
    plan = session.get(Plan, sub.plan_id)
    assert business is not None and plan is not None  # noqa: S101 - foreign keys
    owner = session.scalar(select(User.email).where(User.id == business.owner_user_id))
    return _subscription(sub, business.name, plan, owner)


@router.get("/subscriptions", summary="Subscriptions")
def list_subscriptions(
    access: BillingView,
    session: DbSession,
    status_filter: Annotated[SubscriptionStatus | None, Query(alias="status")] = None,
) -> list[dict[str, Any]]:
    billing.sync(session, _today())
    query = (
        select(Subscription, Business.name, Plan, User.email)
        .join(Business, Business.id == Subscription.business_id)
        .join(Plan, Plan.id == Subscription.plan_id)
        .outerjoin(User, User.id == Business.owner_user_id)
        .order_by(Subscription.updated_at.desc())
        .limit(500)
    )
    if status_filter:
        query = query.where(Subscription.status == status_filter)
    return [_subscription(*row) for row in session.execute(query).tuples().all()]


class StartSubscription(RequestSchema):
    business_id: uuid.UUID
    plan_id: uuid.UUID
    interval: BillingInterval = BillingInterval.MONTHLY
    trial: bool = True


@router.post("/subscriptions", status_code=status.HTTP_201_CREATED, summary="Start a subscription")
def start_subscription(
    body: StartSubscription, access: BillingManage, session: DbSession
) -> dict[str, Any]:
    sub = billing.start(
        session,
        access.user,
        body.business_id,
        body.plan_id,
        body.interval,
        trial=body.trial,
        today=_today(),
    )
    return _subscription_by_id(session, sub)


class ChangePlan(RequestSchema):
    plan_id: uuid.UUID
    interval: BillingInterval
    reason: Reason


@router.post("/subscriptions/{subscription_id}/change-plan", summary="Upgrade or downgrade")
def change_plan(
    subscription_id: uuid.UUID, body: ChangePlan, access: BillingManage, session: DbSession
) -> dict[str, Any]:
    sub = billing.change_plan(
        session,
        access.user,
        billing.get(session, subscription_id),
        body.plan_id,
        body.interval,
        body.reason,
    )
    return _subscription_by_id(session, sub)


class ExtendTrial(RequestSchema):
    days: int = Field(ge=1, le=billing.MAX_TRIAL_EXTENSION_DAYS)
    reason: Reason


@router.post("/subscriptions/{subscription_id}/extend-trial", summary="Extend a trial")
def extend_trial(
    subscription_id: uuid.UUID, body: ExtendTrial, access: BillingManage, session: DbSession
) -> dict[str, Any]:
    sub = billing.extend_trial(
        session,
        access.user,
        billing.get(session, subscription_id),
        body.days,
        body.reason,
        _today(),
    )
    return _subscription_by_id(session, sub)


@router.post("/subscriptions/{subscription_id}/renew", summary="Record one more paid period")
def renew_subscription(
    subscription_id: uuid.UUID, access: BillingManage, session: DbSession
) -> dict[str, Any]:
    sub = billing.renew(session, access.user, billing.get(session, subscription_id), _today())
    return _subscription_by_id(session, sub)


class CancelSubscription(RequestSchema):
    reason: Reason
    at_period_end: bool = True


@router.post("/subscriptions/{subscription_id}/cancel", summary="Cancel now or at period end")
def cancel_subscription(
    subscription_id: uuid.UUID,
    body: CancelSubscription,
    access: BillingManage,
    session: DbSession,
) -> dict[str, Any]:
    sub = billing.cancel(
        session,
        access.user,
        billing.get(session, subscription_id),
        body.reason,
        at_period_end=body.at_period_end,
    )
    return _subscription_by_id(session, sub)


@router.post("/subscriptions/{subscription_id}/resume", summary="Undo a cancellation")
def resume_subscription(
    subscription_id: uuid.UUID, access: BillingManage, session: DbSession
) -> dict[str, Any]:
    sub = billing.resume(session, access.user, billing.get(session, subscription_id), _today())
    return _subscription_by_id(session, sub)


@router.get("/subscriptions/{subscription_id}/history", summary="Subscription history")
def subscription_history(
    subscription_id: uuid.UUID, access: BillingView, session: DbSession
) -> list[dict[str, Any]]:
    billing.get(session, subscription_id)
    plans = {p.id: p.name for p in session.scalars(select(Plan))}
    events = session.execute(
        select(SubscriptionEvent, User.email)
        .outerjoin(User, User.id == SubscriptionEvent.actor_id)
        .where(SubscriptionEvent.subscription_id == subscription_id)
        .order_by(SubscriptionEvent.created_at.desc())
    ).tuples()
    return [
        {
            "id": str(e.id),
            "action": e.action,
            "fromPlan": plans.get(e.from_plan_id) if e.from_plan_id else None,
            "toPlan": plans.get(e.to_plan_id) if e.to_plan_id else None,
            "fromStatus": e.from_status,
            "toStatus": e.to_status,
            "details": e.details,
            "by": email or "automatic",
            "at": e.created_at.isoformat(),
        }
        for e, email in events
    ]


@router.put("/businesses/{business_id}/subscription", summary="Set a business's plan and status")
def set_subscription(
    business_id: uuid.UUID, body: SubscriptionRequest, access: BillingManage, session: DbSession
) -> dict[str, str]:
    if session.get(Business, business_id) is None or session.get(Plan, body.plan_id) is None:
        raise NotFoundError("Business or plan not found.")
    sub = session.scalar(select(Subscription).where(Subscription.business_id == business_id))
    if sub is None:
        sub = Subscription(business_id=business_id, plan_id=body.plan_id, status=body.status)
        session.add(sub)
    if (
        body.status is SubscriptionStatus.CANCELLED
        and sub.status is not SubscriptionStatus.CANCELLED
    ):
        sub.cancelled_at = datetime.now(UTC)
    elif body.status is not SubscriptionStatus.CANCELLED:
        sub.cancelled_at = None
    sub.plan_id, sub.status, sub.current_period_end = (
        body.plan_id,
        body.status,
        body.current_period_end,
    )
    session.flush()
    billing.record_event(session, sub, "set", access.user, status=body.status.value)
    session.commit()
    return {"status": sub.status.value}


class PaymentRequest(RequestSchema):
    business_id: uuid.UUID
    amount: AmountInput = Field(gt=0)
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    method: Annotated[PrintableText, Field(min_length=2, max_length=40)] = "bank transfer"
    reference: Annotated[PrintableText, Field(max_length=120)] | None = None
    paid_on: date


class RefundRequest(RequestSchema):
    amount: AmountInput = Field(gt=0)
    reason: Reason


def _payment(p: Payment, business: str) -> dict[str, Any]:
    return {
        "id": str(p.id),
        "businessId": str(p.business_id),
        "businessName": business,
        "amount": format_amount(p.amount, p.currency),
        "currency": p.currency,
        "status": p.status.value,
        "method": p.method,
        "reference": p.reference,
        "paidOn": p.paid_on.isoformat(),
        "refundedAmount": format_amount(p.refunded_amount, p.currency),
        "refundReason": p.refund_reason,
        "provider": p.provider,
        "failureReason": p.failure_reason,
    }


@router.get("/payments", summary="Subscription payments")
def list_payments(access: BillingView, session: DbSession) -> list[dict[str, Any]]:
    rows = (
        session.execute(
            select(Payment, Business.name)
            .join(Business, Business.id == Payment.business_id)
            .order_by(Payment.paid_on.desc())
            .limit(500)
        )
        .tuples()
        .all()
    )
    return [_payment(p, b) for p, b in rows]


@router.post(
    "/payments",
    status_code=status.HTTP_201_CREATED,
    summary="Record a payment (online payments are on hold)",
)
def record_payment(
    body: PaymentRequest, access: BillingManage, session: DbSession
) -> dict[str, Any]:
    business = session.get(Business, body.business_id)
    if business is None:
        raise NotFoundError("Business not found.")
    check_amount(body.amount, body.currency, "amount")
    payment = Payment(
        **body.model_dump(),
        status=PaymentStatus.PAID,
        refunded_amount=Decimal(0),
        recorded_by=access.user.id,
    )
    session.add(payment)
    session.flush()
    payments.invoice_for_manual_payment(session, payment, datetime.now(UTC).date())
    service.audit(
        session,
        access.user,
        "payment_recorded",
        "payment",
        payment.id,
        business=str(business.id),
        amount=str(body.amount),
        currency=body.currency,
    )
    session.commit()
    return _payment(payment, business.name)


@router.post("/payments/{payment_id}/refund", summary="Refund all or part of a payment")
def refund_payment(
    payment_id: uuid.UUID,
    body: RefundRequest,
    request: Request,
    access: BillingManage,
    session: DbSession,
) -> dict[str, Any]:
    payment = session.get(Payment, payment_id)
    if payment is None:
        raise NotFoundError("Payment not found.")
    check_amount(body.amount, payment.currency, "amount")
    if payment.refunded_amount + body.amount > payment.amount:
        raise UnprocessableError("The refund is more than what's left of the payment.")
    if payment.provider != "manual" and payment.provider_payment_id:
        # The money goes back through the provider that took it.
        left = payment.amount - payment.refunded_amount
        try:
            refund_ref = payments.provider_for(request.app.state.settings, payment.provider).refund(
                payment.provider_payment_id, body.amount, body.amount == left, body.reason
            )
        except (ProviderNotReadyError, ProviderError) as exc:
            raise ConflictError(str(exc), code="provider_error") from None
        if refund_ref:  # remembered, so the provider's own webhook isn't counted again
            payment.refund_refs = [*payment.refund_refs, refund_ref]
    payment.refunded_amount += body.amount
    payment.refund_reason = body.reason
    payment.status = (
        PaymentStatus.REFUNDED
        if payment.refunded_amount == payment.amount
        else PaymentStatus.PARTIALLY_REFUNDED
    )
    service.audit(
        session,
        access.user,
        "payment_refunded",
        "payment",
        payment.id,
        amount=str(body.amount),
        reason=body.reason,
    )
    session.commit()
    business = session.get(Business, payment.business_id)
    return _payment(payment, business.name if business else "")


# --- Audit log and settings -------------------------------------------------------------


@router.get("/audit", summary="Every action by platform staff")
def audit_log(
    access: AuditView,
    session: DbSession,
    action: Annotated[str | None, Query(max_length=60)] = None,
    actor_id: Annotated[uuid.UUID | None, Query(alias="actorId")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[dict[str, Any]]:
    query = (
        select(AdminAction, User.email)
        .join(User, User.id == AdminAction.actor_id)
        .order_by(AdminAction.created_at.desc())
        .limit(limit)
    )
    if action:
        query = query.where(AdminAction.action == action)
    if actor_id:
        query = query.where(AdminAction.actor_id == actor_id)
    return [
        {
            "id": str(a.id),
            "actor": email,
            "action": a.action,
            "targetType": a.target_type,
            "targetId": a.target_id,
            "details": a.details,
            "at": a.created_at.isoformat(),
        }
        for a, email in session.execute(query).tuples().all()
    ]


@router.get("/settings", summary="Platform settings")
def get_settings(access: View, session: DbSession) -> dict[str, Any]:
    return {key: service.setting(session, key) for key in service.SETTINGS}


@router.get("/settings/catalog", summary="Platform settings with labels, groups and limits")
def settings_catalog(access: View, session: DbSession) -> list[dict[str, Any]]:
    return [
        {
            "key": key,
            "value": service.setting(session, key),
            "default": spec.default,
            "group": spec.group,
            "label": spec.label,
            "help": spec.help,
            "minimum": spec.minimum,
            "maximum": spec.maximum,
        }
        for key, spec in service.SETTING_SPECS.items()
    ]


class SettingRequest(RequestSchema):
    value: bool | int | str


@router.put("/settings/{key}", summary="Change a platform setting")
def set_setting(
    key: str, body: SettingRequest, request: Request, access: SettingsManage, session: DbSession
) -> dict[str, Any]:
    spec = service.SETTING_SPECS.get(key)
    if spec is None:
        raise NotFoundError("Unknown setting.")
    value = spec.check(body.value)
    if key == "admin_ip_allowlist" and not service.ip_allowed(str(value), client_ip(request)):
        # Never let the super admin lock themselves out.
        raise UnprocessableError(
            f"Your current address ({client_ip(request)}) must be in the list.",
            code="ip_not_in_allowlist",
        )
    row = session.get(PlatformSetting, key)
    before = service.setting(session, key)
    if row is None:
        session.add(PlatformSetting(key=key, value=value, updated_by=access.user.id))
    else:
        row.value, row.updated_by = value, access.user.id
    service.audit(
        session, access.user, "setting_changed", "setting", key, previous=before, value=value
    )
    if spec.group in {"Security", "Accounts"}:
        security.record(
            session,
            "security_setting_changed",
            Severity.WARNING,
            user=access.user,
            context=request_context(request),
            commit=False,
            setting=key,
            previous=before,
            value=value,
        )
    session.commit()
    return {key: value}


@public_router.get("/notice", summary="The platform-wide message to show users, if any")
def notice(user: CurrentUser, session: DbSession) -> dict[str, str]:
    return {"message": str(service.setting(session, "maintenance_message"))}
