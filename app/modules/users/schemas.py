import uuid
from datetime import datetime

from pydantic import Field, field_validator

from app.modules.access.permissions import BusinessRole, Permission
from app.modules.users.models import PlatformRole
from app.modules.users.rules import DISPLAY_NAME_MAX_LENGTH
from app.shared.schemas import ApiSchema, RequestSchema
from app.shared.text import has_forbidden_characters


class CurrentUserResponse(ApiSchema):
    id: uuid.UUID
    email: str
    display_name: str | None
    platform_role: PlatformRole
    business_role: BusinessRole | None
    # For hiding UI the user cannot use. The API enforces every permission on its own.
    permissions: list[Permission]
    has_business: bool
    created_at: datetime


class UpdateProfileRequest(RequestSchema):
    display_name: str = Field(min_length=1, max_length=DISPLAY_NAME_MAX_LENGTH)

    @field_validator("display_name")
    @classmethod
    def printable_only(cls, value: str) -> str:
        if has_forbidden_characters(value):
            raise ValueError("must not contain control or invisible characters")
        return value
