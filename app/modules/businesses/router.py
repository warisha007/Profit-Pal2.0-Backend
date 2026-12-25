import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentBusiness, DbSession, ManagedBusiness, require_permission
from app.modules.access.permissions import Permission
from app.modules.access.service import AccessContext
from app.modules.businesses import service
from app.modules.businesses.models import Business, TaxRate
from app.modules.businesses.schemas import (
    BusinessResponse,
    CreateBusinessRequest,
    CreateTaxRateRequest,
    TaxRateResponse,
    UpdateBusinessRequest,
    UpdateTaxRateRequest,
)
from app.shared.currencies import currency_decimals
from app.shared.lists import add_item, commit_unique, get_item, list_items, set_archived
from app.shared.money import format_amount, format_percent
from app.shared.schemas import Page, PageParams

router = APIRouter(tags=["business"])

IncludeArchived = Annotated[bool, Query(alias="includeArchived")]


def _business_response(session: Session, business: Business) -> BusinessResponse:
    profile = service.require_profile(business)
    return BusinessResponse(
        id=business.id,
        name=business.name,
        business_type=business.business_type,
        country_code=profile.country_code,
        timezone=profile.timezone,
        base_currency=profile.base_currency,
        currency_decimals=currency_decimals(profile.base_currency),
        currency_locked=service.currency_locked(session, business),
        fiscal_year_start_month=profile.fiscal_year_start_month,
        number_locale=profile.number_locale,
        currency_display=profile.currency_display,
        opening_cash_balance=format_amount(profile.opening_cash_balance, profile.base_currency),
        opening_balance_date=profile.opening_balance_date,
        onboarding_completed=profile.onboarding_completed_at is not None,
        created_at=business.created_at,
    )


@router.post(
    "/business",
    status_code=status.HTTP_201_CREATED,
    response_model=BusinessResponse,
    summary="Create the workspace and seed default categories",
)
def create_business(
    body: CreateBusinessRequest,
    access: Annotated[AccessContext, require_permission(Permission.BUSINESS_CREATE)],
    session: DbSession,
) -> BusinessResponse:
    return _business_response(session, service.create_business(session, access.user, body))


@router.get("/business", response_model=BusinessResponse, summary="Get the business profile")
def get_business(business: CurrentBusiness, session: DbSession) -> BusinessResponse:
    return _business_response(session, business)


@router.patch("/business", response_model=BusinessResponse, summary="Update the business profile")
def update_business(
    body: UpdateBusinessRequest, business: ManagedBusiness, session: DbSession
) -> BusinessResponse:
    service.update_business(session, business, body)
    return _business_response(session, business)


@router.post(
    "/business/onboarding/complete",
    response_model=BusinessResponse,
    summary="Mark setup as finished",
)
def complete_onboarding(business: ManagedBusiness, session: DbSession) -> BusinessResponse:
    service.complete_onboarding(session, business)
    return _business_response(session, business)


def _tax_rate(tax_rate: TaxRate) -> TaxRateResponse:
    return TaxRateResponse(
        id=tax_rate.id,
        name=tax_rate.name,
        rate=format_percent(tax_rate.rate) or "0",
        archived_at=tax_rate.archived_at,
        created_at=tax_rate.created_at,
    )


@router.get("/tax-rates", response_model=Page[TaxRateResponse], summary="List tax lines")
def list_tax_rates(
    business: CurrentBusiness,
    session: DbSession,
    page: Annotated[PageParams, Depends()],
    include_archived: IncludeArchived = False,
) -> Page[TaxRateResponse]:
    items, total = list_items(
        session, TaxRate, business.id, include_archived=include_archived, page=page
    )
    return Page[TaxRateResponse](
        items=[_tax_rate(item) for item in items], total=total, limit=page.limit, offset=page.offset
    )


@router.post(
    "/tax-rates",
    status_code=status.HTTP_201_CREATED,
    response_model=TaxRateResponse,
    summary="Add a tax line",
)
def create_tax_rate(
    body: CreateTaxRateRequest, business: ManagedBusiness, session: DbSession
) -> TaxRateResponse:
    tax_rate = TaxRate(business_id=business.id, name=body.name, rate=body.rate)
    add_item(session, tax_rate, "tax line")
    return _tax_rate(tax_rate)


@router.patch("/tax-rates/{tax_rate_id}", response_model=TaxRateResponse, summary="Edit a tax line")
def update_tax_rate(
    tax_rate_id: uuid.UUID,
    body: UpdateTaxRateRequest,
    business: ManagedBusiness,
    session: DbSession,
) -> TaxRateResponse:
    tax_rate = get_item(session, TaxRate, business.id, tax_rate_id, "tax line")
    if body.name is not None:
        tax_rate.name = body.name
    if body.rate is not None:
        tax_rate.rate = body.rate
    set_archived(tax_rate, body.archived)
    commit_unique(session, "tax line")
    return _tax_rate(tax_rate)
