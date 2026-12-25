"""Every number the product shows, from the calculation engine (see CALCULATIONS.md)."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentBusiness, CurrentUser, DbSession, ManagedBusiness
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.engine import CALC_VERSION, Report
from app.engine.calculate import trend_report
from app.engine.trends import Granularity
from app.modules.audit import service as audit
from app.modules.businesses.models import Business
from app.modules.businesses.service import require_profile
from app.modules.metrics import service
from app.modules.metrics.models import BalanceCheck
from app.modules.metrics.schemas import (
    BalanceCheckRequest,
    BalanceCheckResponse,
    BucketResponse,
    DataQualityResponse,
    MetricResponse,
    ReportResponse,
    TrendsResponse,
)
from app.modules.transactions import recurring
from app.modules.transactions.service import EARLIEST_DATE, business_today
from app.shared.money import check_amount, format_amount

router = APIRouter(tags=["metrics"])

MAX_DAYS = 366 * 50
MAX_WEEKS = 7 * 160  # about three years of weekly buckets
MAX_CHECKS_PER_DAY = 20
DateFrom = Annotated[date | None, Query(alias="dateFrom")]
DateTo = Annotated[date | None, Query(alias="dateTo")]
TargetMargin = Annotated[Decimal | None, Query(alias="targetMargin", ge=0, lt=100)]


def _invalid(field: str, message: str) -> UnprocessableError:
    return UnprocessableError(
        message, details=[{"field": field, "message": message, "type": "invalid"}]
    )


def _report(
    session: Session,
    business: Business,
    date_from: date | None,
    date_to: date | None,
    target_margin: Decimal | None = None,
) -> Report:
    recurring.catch_up(session, business)
    start, end = report_period(business, date_from, date_to)
    return service.report(session, business, start, end, target_margin)


def report_period(
    business: Business, date_from: date | None, date_to: date | None
) -> tuple[date, date]:
    """The requested period (default: this month to today), checked."""
    today = business_today(business)
    start, end = date_from or today.replace(day=1), date_to or today
    if start > end:
        raise _invalid("dateFrom", "The start date must be on or before the end date.")
    if (end - start).days > MAX_DAYS:
        raise _invalid("dateTo", "Choose a range of at most 50 years.")
    return start, end


@router.get("/metrics", response_model=ReportResponse, summary="All metrics for a period")
def get_metrics(
    business: CurrentBusiness,
    session: DbSession,
    date_from: DateFrom = None,
    date_to: DateTo = None,
    target_margin: TargetMargin = None,
) -> ReportResponse:
    report = _report(session, business, date_from, date_to, target_margin)
    return ReportResponse.model_validate(report.model_dump())


@router.get(
    "/metrics/trends", response_model=TrendsResponse, summary="Headline figures per week or month"
)
def get_trends(
    business: CurrentBusiness,
    session: DbSession,
    date_from: DateFrom = None,
    date_to: DateTo = None,
    granularity: Granularity = Granularity.MONTH,
) -> TrendsResponse:
    recurring.catch_up(session, business)
    start, end = report_period(business, date_from, date_to)
    limit = MAX_WEEKS if granularity is Granularity.WEEK else MAX_DAYS
    if (end - start).days > limit:
        raise _invalid("dateTo", "That range has too many weeks; choose months or a shorter range.")
    data = service.build_input(session, business, start, end)
    buckets = trend_report(data, granularity)
    return TrendsResponse(
        calc_version=CALC_VERSION,
        currency=data.currency,
        granularity=granularity.value,
        buckets=[BucketResponse.model_validate(b.model_dump()) for b in buckets],
    )


@router.get("/metrics/{key}", response_model=MetricResponse, summary="One metric with its detail")
def get_metric(
    key: str,
    business: CurrentBusiness,
    session: DbSession,
    date_from: DateFrom = None,
    date_to: DateTo = None,
) -> MetricResponse:
    report = _report(session, business, date_from, date_to)
    for metric in report.metrics:
        if metric.key == key:
            return MetricResponse.model_validate(metric.model_dump())
    raise NotFoundError("There is no metric with this key.")


@router.get(
    "/data-quality", response_model=DataQualityResponse, summary="Data-quality checks for a period"
)
def get_data_quality(
    business: CurrentBusiness,
    session: DbSession,
    date_from: DateFrom = None,
    date_to: DateTo = None,
) -> DataQualityResponse:
    report = _report(session, business, date_from, date_to)
    return DataQualityResponse.model_validate(report.data_quality.model_dump())


@router.get(
    "/data-quality/balance-check",
    response_model=BalanceCheckResponse | None,
    summary="The latest cash balance check",
)
def get_balance_check(business: CurrentBusiness, session: DbSession) -> BalanceCheckResponse | None:
    check = service.latest_balance_check(session, business)
    return None if check is None else _check_response(business, check)


def _check_response(business: Business, check: BalanceCheck) -> BalanceCheckResponse:
    return BalanceCheckResponse(
        id=check.id,
        checked_on=check.checked_on,
        balance=format_amount(check.balance, require_profile(business).base_currency),
        created_at=check.created_at,
    )


@router.post(
    "/data-quality/balance-check",
    status_code=status.HTTP_201_CREATED,
    response_model=BalanceCheckResponse,
    summary="Record the real cash balance on a date",
)
def add_balance_check(
    body: BalanceCheckRequest, business: ManagedBusiness, user: CurrentUser, session: DbSession
) -> BalanceCheckResponse:
    check_amount(body.balance, require_profile(business).base_currency, "balance")
    if not EARLIEST_DATE <= body.checked_on <= business_today(business):
        raise _invalid("checkedOn", "Choose a date that is not in the future.")
    since = datetime.now(UTC) - timedelta(days=1)
    recent = session.scalar(
        select(func.count()).where(
            BalanceCheck.business_id == business.id, BalanceCheck.created_at >= since
        )
    )
    if (recent or 0) >= MAX_CHECKS_PER_DAY:
        raise ConflictError(
            f"You can save at most {MAX_CHECKS_PER_DAY} cash checks a day.", code="check_limit"
        )
    check = BalanceCheck(
        business_id=business.id,
        checked_on=body.checked_on,
        balance=body.balance,
        created_by=user.id,
    )
    session.add(check)
    session.flush()
    audit.record(
        session,
        business_id=business.id,
        entity_type="balance_check",
        entity_id=check.id,
        action="created",
        actor_id=user.id,
        after={"checked_on": body.checked_on.isoformat(), "balance": str(body.balance)},
    )
    session.commit()
    session.refresh(check)
    return _check_response(business, check)
