from typing import Annotated

from fastapi import APIRouter

from app.api.dependencies import require_permission
from app.modules.access.permissions import Permission
from app.modules.access.service import AccessContext
from app.modules.reference.data import country_names, country_timezones, region_defaults
from app.shared.currencies import CURRENCY_DECIMALS
from app.shared.schemas import ApiSchema

router = APIRouter(prefix="/reference", tags=["reference"])


class CurrencyInfo(ApiSchema):
    code: str
    decimals: int


class RegionDefaultsInfo(ApiSchema):
    currency: str | None
    timezone: str | None
    fiscal_year_start_month: int
    number_locale: str


class CountryInfo(ApiSchema):
    code: str
    name: str
    timezones: list[str]
    defaults: RegionDefaultsInfo


class ReferenceResponse(ApiSchema):
    currencies: list[CurrencyInfo]
    countries: list[CountryInfo]


@router.get("", response_model=ReferenceResponse, summary="Currencies and countries for setup")
def get_reference(
    _: Annotated[AccessContext, require_permission(Permission.ACCOUNT_READ)],
) -> ReferenceResponse:
    zones = country_timezones()
    return ReferenceResponse(
        currencies=[
            CurrencyInfo(code=code, decimals=decimals)
            for code, decimals in sorted(CURRENCY_DECIMALS.items())
        ],
        countries=[
            CountryInfo(
                code=code,
                name=name,
                timezones=zones.get(code, []),
                defaults=RegionDefaultsInfo.model_validate(region_defaults(code)),
            )
            for code, name in sorted(country_names().items(), key=lambda item: item[1])
        ],
    )
