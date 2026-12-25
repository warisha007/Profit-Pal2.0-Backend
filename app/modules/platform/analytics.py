"""Platform analytics for staff: growth, retention, acquisition, feature usage, trial conversion,
churn, revenue and engagement. Counts only: no business's figures are read, except the
platform's own subscription payments.

Activity (sign-ins, active days) is recorded from the release of account activity tracking;
retention and engagement before that show no activity.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import InstrumentedAttribute, Session

from app.modules.activity.models import ActivityDay
from app.modules.alerts.models import Alert
from app.modules.assistant.models import UsageRecord
from app.modules.businesses.models import Business
from app.modules.imports.models import ImportBatch
from app.modules.orders.models import SalesOrder
from app.modules.platform.models import (
    BillingInterval,
    Payment,
    Plan,
    Subscription,
    SubscriptionEvent,
    SubscriptionStatus,
)
from app.modules.quick_entry.models import QuickEntryLog
from app.modules.scenarios.models import Budget, Scenario
from app.modules.transactions.models import RecurringTemplate, Transaction, TransactionSource
from app.modules.users.models import AccountStatus, User
from app.shared.money import format_amount

# (key, label, model, extra condition) - what counts as using each feature.
FEATURES: list[tuple[str, str, Any, Any]] = [
    ("manual", "Manual entries", Transaction, Transaction.source == TransactionSource.MANUAL),
    ("quick_entry", "Quick entry", QuickEntryLog, None),
    ("quick_entry_ai", "AI help in quick entry", QuickEntryLog, QuickEntryLog.used_ai.is_(True)),
    ("assistant", "AI assistant questions", UsageRecord, None),
    ("imports", "Excel / CSV imports", ImportBatch, None),
    ("orders", "Sales orders", SalesOrder, None),
    ("recurring", "Recurring entries set up", RecurringTemplate, None),
    ("scenarios", "Scenarios", Scenario, None),
    ("budgets", "Budgets", Budget, None),
    ("alerts", "Alerts raised", Alert, None),
]


def _month_start(day: date, back: int = 0) -> date:
    index = day.year * 12 + day.month - 1 - back
    return date(index // 12, index % 12 + 1, 1)


def _months(today: date, count: int) -> list[date]:
    return [_month_start(today, back) for back in range(count - 1, -1, -1)]


def _pct(part: float, whole: float) -> str | None:
    return f"{part * 100 / whole:.1f}" if whole else None


def growth(session: Session, today: date) -> list[dict[str, Any]]:
    """New accounts and businesses per month for 12 months, and the running total."""
    months = _months(today, 12)
    first = months[0]
    month_of = func.date_trunc("month", User.created_at)
    new_users = dict(
        session.execute(
            select(month_of, func.count()).where(User.created_at >= first).group_by(month_of)
        )
        .tuples()
        .all()
    )
    biz_month = func.date_trunc("month", Business.created_at)
    new_businesses = dict(
        session.execute(
            select(biz_month, func.count()).where(Business.created_at >= first).group_by(biz_month)
        )
        .tuples()
        .all()
    )
    total = session.scalar(select(func.count()).where(User.created_at < first)) or 0
    rows = []
    for month in months:
        added = next((n for m, n in new_users.items() if m.date() == month), 0)
        total += added
        rows.append(
            {
                "month": month.strftime("%Y-%m"),
                "newUsers": added,
                "newBusinesses": next(
                    (n for m, n in new_businesses.items() if m.date() == month), 0
                ),
                "totalUsers": total,
            }
        )
    return rows


def retention(session: Session, today: date) -> list[dict[str, Any]]:
    """Monthly sign-up cohorts (last 6): % of each cohort active in its month and later ones."""
    months = _months(today, 6)
    users = session.execute(
        select(User.id, User.created_at).where(
            User.created_at >= months[0], User.status != AccountStatus.DELETED
        )
    ).tuples()
    cohort_of = {uid: _month_start(created.date()) for uid, created in users}
    active: dict[date, set[Any]] = defaultdict(set)  # month -> active user ids
    if cohort_of:
        for uid, day in session.execute(
            select(ActivityDay.user_id, ActivityDay.day).where(
                ActivityDay.user_id.in_(cohort_of), ActivityDay.day >= months[0]
            )
        ).tuples():
            active[_month_start(day)].add(uid)
    rows = []
    for cohort in months:
        members = {uid for uid, m in cohort_of.items() if m == cohort}
        later = [m for m in months if m >= cohort]
        rows.append(
            {
                "cohort": cohort.strftime("%Y-%m"),
                "size": len(members),
                # Month 0 is the sign-up month, month 1 the next, ...
                "retained": [_pct(len(members & active[m]), len(members)) for m in later],
            }
        )
    return rows


def acquisition(session: Session, today: date) -> dict[str, Any]:
    weeks_back = 12
    start = today - timedelta(days=today.weekday()) - timedelta(weeks=weeks_back - 1)
    week_of = func.date_trunc("week", User.created_at)
    per_week = {
        w.date(): n
        for w, n in session.execute(
            select(week_of, func.count()).where(User.created_at >= start).group_by(week_of)
        ).tuples()
    }
    by_type = session.execute(
        select(Business.business_type, func.count()).group_by(Business.business_type)
    ).tuples()
    return {
        "signupsByWeek": [
            {"week": (w := start + timedelta(weeks=i)).isoformat(), "signups": per_week.get(w, 0)}
            for i in range(weeks_back)
        ],
        "businessesByType": {t.value: n for t, n in by_type},
    }


def feature_usage(session: Session, today: date) -> list[dict[str, Any]]:
    """Use in the last 30 days: how often, and by how many businesses (adoption)."""
    since = today - timedelta(days=30)
    businesses = session.scalar(select(func.count()).select_from(Business)) or 0
    rows = []
    for key, label, model, condition in FEATURES:
        created: InstrumentedAttribute[Any] = model.created_at
        where = [created >= since, *([condition] if condition is not None else [])]
        uses, users = session.execute(
            select(func.count(), func.count(func.distinct(model.business_id))).where(*where)
        ).one()
        rows.append(
            {
                "key": key,
                "label": label,
                "uses30Days": uses,
                "businesses": users,
                "adoption": _pct(users, businesses),
            }
        )
    return sorted(rows, key=lambda r: (-r["uses30Days"], r["label"]))


def subscriptions(session: Session, today: date) -> dict[str, Any]:
    """Trial-to-paid conversion and subscriptions started / cancelled per month."""
    events = session.execute(
        select(
            SubscriptionEvent.subscription_id,
            SubscriptionEvent.action,
            SubscriptionEvent.to_status,
            SubscriptionEvent.details,
            SubscriptionEvent.created_at,
        ).order_by(SubscriptionEvent.created_at)
    ).tuples()
    trials: set[Any] = set()
    converted: set[Any] = set()
    months = _months(today, 12)
    started: dict[date, int] = defaultdict(int)
    cancelled: dict[date, int] = defaultdict(int)
    for sub_id, action, to_status, details, at in events:
        month = _month_start(at.date())
        if action == "started":
            started[month] += 1
            if details.get("trial"):
                trials.add(sub_id)
        elif action == "cancelled":
            cancelled[month] += 1
        if sub_id in trials and to_status == SubscriptionStatus.ACTIVE.value:
            converted.add(sub_id)
    still_trial = set(
        session.scalars(
            select(Subscription.id).where(Subscription.status == SubscriptionStatus.TRIAL)
        )
    )
    decided = (trials - still_trial) | converted  # trials that ended, one way or the other
    return {
        "trialsStarted": len(trials),
        "trialsInProgress": len(trials & still_trial),
        "trialsConverted": len(converted),
        "trialConversionRate": _pct(len(converted), len(decided)),
        "byMonth": [
            {"month": m.strftime("%Y-%m"), "started": started[m], "cancelled": cancelled[m]}
            for m in months
        ],
    }


def revenue(session: Session, today: date, churn_rate: str | None) -> dict[str, Any]:
    """MRR by plan, average revenue per customer, and an estimated lifetime value."""
    monthly = case(
        (Subscription.interval == BillingInterval.YEARLY, Plan.yearly_price / 12),
        else_=Plan.monthly_price,
    )
    by_plan = session.execute(
        select(Plan.name, Plan.currency, func.count(), func.sum(monthly))
        .join(Subscription, and_(Subscription.plan_id == Plan.id))
        .where(Subscription.status == SubscriptionStatus.ACTIVE)
        .group_by(Plan.name, Plan.currency)
        .order_by(func.sum(monthly).desc())
    ).tuples()
    rows = list(by_plan)
    plans = [
        {"plan": name, "currency": c, "subscriptions": n, "mrr": format_amount(Decimal(m), c)}
        for name, c, n, m in rows
    ]
    paid = session.execute(
        select(
            Payment.currency,
            func.sum(Payment.amount - Payment.refunded_amount),
            func.count(func.distinct(Payment.business_id)),
        ).group_by(Payment.currency)
    ).tuples()
    per_customer = {
        c: format_amount(Decimal(total) / customers, c) for c, total, customers in paid if customers
    }
    # LTV: average monthly revenue per active subscription / monthly churn rate.
    churn = Decimal(churn_rate) / 100 if churn_rate is not None and churn_rate != "0.0" else None
    totals: dict[str, list[Decimal]] = defaultdict(lambda: [Decimal(0), Decimal(0)])
    for _, c, n, m in rows:
        totals[c][0] += Decimal(m)
        totals[c][1] += n
    lifetime = (
        {c: format_amount(mrr / count / churn, c) for c, (mrr, count) in totals.items() if count}
        if churn
        else {}
    )
    return {
        "mrrByPlan": plans,
        "averageRevenuePerCustomer": per_customer,
        "lifetimeValue": lifetime,
        "lifetimeValueNote": None
        if churn is not None
        else "Needs at least one cancellation in the last 30 days to estimate.",
    }


def engagement(session: Session, today: date) -> dict[str, Any]:
    since = today - timedelta(days=30)
    days = session.execute(
        select(ActivityDay.day, func.count())
        .where(ActivityDay.day > since)
        .group_by(ActivityDay.day)
    ).tuples()
    daily = [n for _, n in days]
    monthly = (
        session.scalar(
            select(func.count(func.distinct(ActivityDay.user_id))).where(ActivityDay.day > since)
        )
        or 0
    )
    average_daily = sum(daily) / 30
    return {
        "averageDailyActive": f"{average_daily:.1f}",
        "monthlyActive": monthly,
        # Stickiness: on an average day, the share of this month's users who came back.
        "stickiness": _pct(average_daily, monthly),
        "activeDaysPerUser": f"{sum(daily) / monthly:.1f}" if monthly else None,
    }


def churn_30_days(session: Session, now: datetime) -> tuple[int, str | None]:
    """Subscriptions cancelled in the last 30 days, and that as a % of those paying or on trial
    at its start (still on + cancelled since)."""
    cancelled = (
        session.scalar(
            select(func.count()).where(
                Subscription.status == SubscriptionStatus.CANCELLED,
                Subscription.cancelled_at >= now - timedelta(days=30),
            )
        )
        or 0
    )
    still_on = (
        session.scalar(
            select(func.count()).where(
                Subscription.status.in_(
                    [
                        SubscriptionStatus.ACTIVE,
                        SubscriptionStatus.TRIAL,
                        SubscriptionStatus.PAST_DUE,
                    ]
                )
            )
        )
        or 0
    )
    return cancelled, _pct(cancelled, still_on + cancelled)


def report(session: Session, now: datetime) -> dict[str, Any]:
    today = now.date()
    churn_rate = churn_30_days(session, now)[1]
    return {
        "growth": growth(session, today),
        "retention": retention(session, today),
        "acquisition": acquisition(session, today),
        "features": feature_usage(session, today),
        "subscriptions": subscriptions(session, today),
        "revenue": revenue(session, today, churn_rate),
        "engagement": engagement(session, today),
    }
