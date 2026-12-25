from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, UnprocessableError
from app.modules.businesses.models import Business, BusinessProfile
from app.modules.businesses.schemas import CreateBusinessRequest, UpdateBusinessRequest
from app.modules.catalog.models import Product, Service
from app.modules.categories.service import seed_default_categories
from app.modules.platform.billing import record_event
from app.modules.platform.models import BillingInterval, Plan, Subscription, SubscriptionStatus
from app.modules.reference.data import region_defaults
from app.modules.transactions.models import Transaction
from app.modules.users.models import User
from app.shared.money import check_amount, fits_currency


def find_business_for_owner(session: Session, owner: User) -> Business | None:
    """The caller's business, looked up from the authenticated account only.

    No endpoint accepts a business ID from the client: the tenant is always derived from the
    verified identity, so one account can never address another account's business.
    """
    return session.scalar(select(Business).where(Business.owner_user_id == owner.id))


def get_business_for_owner(session: Session, owner: User) -> Business:
    business = find_business_for_owner(session, owner)
    if business is None:
        raise business_not_set_up()
    return business


def business_not_set_up() -> ConflictError:
    return ConflictError("Set up your business first.", code="business_not_set_up")


def require_profile(business: Business) -> BusinessProfile:
    if business.profile is None:
        raise business_not_set_up()
    return business.profile


def start_trial(session: Session, business: Business) -> None:
    """Every new workspace starts on the free trial of the Pro plan (when the plan offers one)."""
    plan = session.scalar(select(Plan).where(Plan.code == "pro", Plan.active.is_(True)))
    if plan is None or plan.trial_days <= 0:
        return
    ends = datetime.now(UTC).date() + timedelta(days=plan.trial_days)
    sub = Subscription(
        business_id=business.id,
        plan_id=plan.id,
        status=SubscriptionStatus.TRIAL,
        interval=BillingInterval.MONTHLY,
        trial_ends_at=ends,
        current_period_end=ends,
    )
    session.add(sub)
    session.flush()
    record_event(session, sub, "started", None, plan=plan.code, interval="monthly", trial=True)


def create_business(session: Session, owner: User, body: CreateBusinessRequest) -> Business:
    """Creates the workspace and its profile, and seeds the default categories for its type."""
    already_exists = ConflictError(
        "This account already has a business.", code="business_already_exists"
    )
    if find_business_for_owner(session, owner) is not None:
        raise already_exists

    business = Business(owner_user_id=owner.id, name=body.name, business_type=body.business_type)
    business.profile = BusinessProfile(
        country_code=body.country_code,
        timezone=body.timezone,
        base_currency=body.base_currency,
        fiscal_year_start_month=body.fiscal_year_start_month,
        number_locale=body.number_locale or region_defaults(body.country_code).number_locale,
        currency_display=body.currency_display,
    )
    session.add(business)
    try:
        session.flush()
        seed_default_categories(session, business.id, body.business_type)
        start_trial(session, business)
        session.commit()
    except IntegrityError:  # a concurrent request created it first
        session.rollback()
        raise already_exists from None
    return business


def update_business(session: Session, business: Business, body: UpdateBusinessRequest) -> None:
    profile = require_profile(business)
    sent = body.model_fields_set

    if body.name is not None:
        business.name = body.name
    if body.business_type is not None and body.business_type != business.business_type:
        # Nothing is deleted: the sidebar changes and the new type's defaults are added.
        business.business_type = body.business_type
        seed_default_categories(session, business.id, body.business_type)
    for field in ("country_code", "timezone", "fiscal_year_start_month", "number_locale"):
        if (value := getattr(body, field)) is not None:
            setattr(profile, field, value)
    if body.currency_display is not None:
        profile.currency_display = body.currency_display

    currency = body.base_currency or profile.base_currency
    if currency != profile.base_currency and currency_locked(session, business):
        raise ConflictError(
            "The currency can't change once transactions exist: amounts are never converted.",
            code="currency_locked",
        )
    amount = (
        body.opening_cash_balance
        if "opening_cash_balance" in sent
        else profile.opening_cash_balance
    )
    day = (
        body.opening_balance_date
        if "opening_balance_date" in sent
        else profile.opening_balance_date
    )
    if (amount is None) != (day is None):
        message = "Enter both the opening balance and its date, or neither."
        field = "openingBalanceDate" if day is None else "openingCashBalance"
        raise UnprocessableError(
            message, details=[{"field": field, "message": message, "type": "missing"}]
        )
    check_amount(amount, currency, "openingCashBalance")
    if currency != profile.base_currency:
        _check_saved_amounts_fit(session, business, currency)

    profile.base_currency = currency
    profile.opening_cash_balance = amount
    profile.opening_balance_date = day
    session.commit()


def currency_locked(session: Session, business: Business) -> bool:
    """The base currency is fixed once any transaction (archived included) exists."""
    first = session.scalar(
        select(Transaction.id).where(Transaction.business_id == business.id).limit(1)
    )
    return first is not None


def _check_saved_amounts_fit(session: Session, business: Business, currency: str) -> None:
    """Changing the currency never converts amounts, so every saved amount must already be
    valid in the new currency (e.g. PKR 10.50 cannot become JPY)."""
    values: list[Decimal | None] = []
    for unit_cost, selling_price in session.execute(
        select(Product.unit_cost, Product.selling_price).where(Product.business_id == business.id)
    ):
        values += [unit_cost, selling_price]
    values += session.scalars(
        select(Service.default_rate).where(Service.business_id == business.id)
    ).all()
    if any(value is not None and not fits_currency(value, currency) for value in values):
        message = (
            f"Some saved prices or rates have more decimals than {currency} allows. "
            "Update them first."
        )
        raise UnprocessableError(
            message,
            details=[{"field": "baseCurrency", "message": message, "type": "currency_decimals"}],
        )


def complete_onboarding(session: Session, business: Business) -> None:
    profile = require_profile(business)
    if profile.onboarding_completed_at is None:
        profile.onboarding_completed_at = datetime.now(UTC)
        session.commit()
