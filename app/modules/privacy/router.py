import uuid
from datetime import datetime

from fastapi import APIRouter, status
from pydantic import Field

from app.api.dependencies import CurrentUser, DbSession, ManagedBusiness
from app.modules.privacy import service
from app.modules.privacy.models import DeletionStatus
from app.shared.schemas import ApiSchema, RequestSchema

router = APIRouter(prefix="/privacy", tags=["privacy"])


class DeletionRequestResponse(ApiSchema):
    id: uuid.UUID
    status: DeletionStatus
    delete_after: datetime
    created_at: datetime


class DeletionRequestBody(RequestSchema):
    confirm_name: str = Field(min_length=1, max_length=160)


@router.get(
    "/deletion-request",
    response_model=DeletionRequestResponse | None,
    summary="The pending deletion request, if any",
)
def get_request(business: ManagedBusiness, session: DbSession) -> DeletionRequestResponse | None:
    request = service.pending_request(session, business)
    return None if request is None else DeletionRequestResponse.model_validate(request)


@router.post(
    "/deletion-request",
    status_code=status.HTTP_201_CREATED,
    response_model=DeletionRequestResponse,
    summary="Ask for the whole workspace to be deleted (after a 7-day cooling-off period)",
)
def request_deletion(
    body: DeletionRequestBody, business: ManagedBusiness, user: CurrentUser, session: DbSession
) -> DeletionRequestResponse:
    return DeletionRequestResponse.model_validate(
        service.request_deletion(session, business, user, body.confirm_name)
    )


@router.post(
    "/deletion-request/cancel",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Cancel the pending deletion",
)
def cancel(business: ManagedBusiness, user: CurrentUser, session: DbSession) -> None:
    service.cancel_deletion(session, business, user)
