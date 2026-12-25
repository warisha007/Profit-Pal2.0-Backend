from typing import Annotated

from fastapi import APIRouter, Depends, Request

from app.api.dependencies import CurrentUser, DbSession, ManagedBusiness, get_settings
from app.core.config import Settings
from app.modules.quick_entry import service
from app.modules.quick_entry.ai import Extractor
from app.modules.quick_entry.schemas import ParseRequest, ParseResponse

router = APIRouter(prefix="/quick-entry", tags=["quick entry"])


def get_extractor(request: Request) -> Extractor:
    extractor: Extractor = request.app.state.extractor
    return extractor


@router.post(
    "/parse",
    response_model=ParseResponse,
    summary="Read a plain-language note into draft transactions (nothing is saved)",
)
def parse(
    body: ParseRequest,
    business: ManagedBusiness,
    user: CurrentUser,
    session: DbSession,
    extractor: Annotated[Extractor, Depends(get_extractor)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ParseResponse:
    return service.parse_note(
        session,
        business,
        user,
        body.text,
        extractor,
        daily_ai_limit=settings.ai_daily_limit_per_business,
    )
