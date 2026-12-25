from typing import Annotated

from fastapi import APIRouter

from app.api.dependencies import DbSession, require_permission
from app.modules.access.permissions import Permission
from app.modules.access.service import AccessContext
from app.modules.users import service
from app.modules.users.schemas import CurrentUserResponse, UpdateProfileRequest

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me", response_model=CurrentUserResponse, summary="Get the signed-in user")
def get_me(
    access: Annotated[AccessContext, require_permission(Permission.ACCOUNT_READ)],
) -> CurrentUserResponse:
    return _to_response(access)


@router.patch(
    "/me", response_model=CurrentUserResponse, summary="Update the signed-in user's profile"
)
def update_me(
    body: UpdateProfileRequest,
    access: Annotated[AccessContext, require_permission(Permission.ACCOUNT_UPDATE)],
    session: DbSession,
) -> CurrentUserResponse:
    service.update_profile(session, access.user, display_name=body.display_name)
    return _to_response(access)


def _to_response(access: AccessContext) -> CurrentUserResponse:
    user = access.user
    return CurrentUserResponse(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        platform_role=user.platform_role,
        business_role=access.business_role,
        permissions=sorted(access.permissions),
        has_business=access.business is not None,
        created_at=user.created_at,
    )
