import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentBusiness, DbSession, ManagedBusiness
from app.core.exceptions import UnprocessableError
from app.modules.categories.models import Category, CategoryKind, CategoryRole, CostBehaviour
from app.shared.lists import add_item, commit_unique, get_item, list_items, set_archived
from app.shared.schemas import ItemName, ListItemResponse, Page, PageParams, RequestSchema

router = APIRouter(prefix="/categories", tags=["categories"])


# Roles that make sense for each kind (CALCULATIONS.md). Refunds and discounts are money out.
INCOME_ROLES = {CategoryRole.OTHER_INCOME}


class CategoryResponse(ListItemResponse):
    kind: CategoryKind
    is_default: bool
    role: CategoryRole | None
    behaviour: CostBehaviour | None


def _check_role(
    kind: CategoryKind, role: CategoryRole | None, behaviour: CostBehaviour | None
) -> None:
    def invalid(field: str, message: str) -> UnprocessableError:
        return UnprocessableError(
            message, details=[{"field": field, "message": message, "type": "invalid"}]
        )

    if role is not None and (role in INCOME_ROLES) != (kind is CategoryKind.INCOME):
        raise invalid("role", "This role doesn't fit this kind of category.")
    if behaviour is not None and kind is CategoryKind.INCOME:
        raise invalid("behaviour", "Only cost categories are fixed or variable.")


class CreateCategoryRequest(RequestSchema):
    kind: CategoryKind
    name: ItemName
    role: CategoryRole | None = None
    behaviour: CostBehaviour | None = None


class UpdateCategoryRequest(RequestSchema):
    """`role` and `behaviour` accept null to clear them."""

    name: ItemName | None = None
    archived: bool | None = None
    role: CategoryRole | None = None
    behaviour: CostBehaviour | None = None


@router.get("", response_model=Page[CategoryResponse], summary="List categories")
def list_categories(
    business: CurrentBusiness,
    session: DbSession,
    page: Annotated[PageParams, Depends()],
    kind: CategoryKind | None = None,
    include_archived: Annotated[bool, Query(alias="includeArchived")] = False,
) -> Page[CategoryResponse]:
    items, total = list_items(
        session,
        Category,
        business.id,
        include_archived=include_archived,
        page=page,
        filters=[] if kind is None else [Category.kind == kind],
    )
    return Page[CategoryResponse](
        items=[CategoryResponse.model_validate(item) for item in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=CategoryResponse,
    summary="Add a category",
)
def create_category(
    body: CreateCategoryRequest, business: ManagedBusiness, session: DbSession
) -> CategoryResponse:
    _check_role(body.kind, body.role, body.behaviour)
    category = Category(
        business_id=business.id,
        kind=body.kind,
        name=body.name,
        role=body.role,
        behaviour=body.behaviour,
    )
    add_item(session, category, "category")
    return CategoryResponse.model_validate(category)


@router.patch(
    "/{category_id}",
    response_model=CategoryResponse,
    summary="Rename, archive, or set the role of a category",
)
def update_category(
    category_id: uuid.UUID,
    body: UpdateCategoryRequest,
    business: ManagedBusiness,
    session: DbSession,
) -> CategoryResponse:
    category = get_item(session, Category, business.id, category_id, "category")
    if body.name is not None:
        category.name = body.name
    for field in ("role", "behaviour"):
        if field in body.model_fields_set:
            setattr(category, field, getattr(body, field))
    _check_role(category.kind, category.role, category.behaviour)
    set_archived(category, body.archived)
    commit_unique(session, "category")
    return CategoryResponse.model_validate(category)
