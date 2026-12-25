import uuid
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentBusiness, DbSession, ManagedBusiness
from app.core.exceptions import UnprocessableError
from app.infrastructure.database.base import BusinessListItem
from app.modules.businesses.models import Business
from app.modules.businesses.service import require_profile
from app.modules.catalog.models import (
    Client,
    Product,
    ProductCostComponent,
    Project,
    SalesChannel,
    Service,
)
from app.modules.catalog.schemas import (
    ChannelResponse,
    ComponentResponse,
    ComponentsRequest,
    CreateChannelRequest,
    CreateProductRequest,
    CreateProjectRequest,
    CreateServiceRequest,
    NamedItemRequest,
    ProductResponse,
    ProjectResponse,
    ServiceResponse,
    UpdateChannelRequest,
    UpdateNamedItemRequest,
    UpdateProductRequest,
    UpdateProjectRequest,
    UpdateServiceRequest,
)
from app.shared.lists import add_item, commit_unique, get_item, list_items, set_archived
from app.shared.money import check_amount, format_amount, format_percent
from app.shared.schemas import ListItemResponse, Page, PageParams

router = APIRouter(tags=["catalog"])

Paging = Annotated[PageParams, Depends()]
IncludeArchived = Annotated[bool, Query(alias="includeArchived")]


def _base(item: BusinessListItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "name": item.name,
        "archived_at": item.archived_at,
        "created_at": item.created_at,
    }


def _currency(business: Business) -> str:
    return require_profile(business).base_currency


# --- Products (product mode) ---------------------------------------------------------------


def _product(product: Product, currency: str) -> ProductResponse:
    return ProductResponse(
        **_base(product),
        unit_cost=format_amount(product.unit_cost, currency),
        selling_price=format_amount(product.selling_price, currency),
        components=[
            ComponentResponse(name=c.name, kind=c.kind, amount=format_amount(c.amount, currency))
            for c in product.components
        ],
    )


@router.get("/products", response_model=Page[ProductResponse], summary="List products")
def list_products(
    business: CurrentBusiness,
    session: DbSession,
    page: Paging,
    include_archived: IncludeArchived = False,
) -> Page[ProductResponse]:
    items, total = list_items(
        session, Product, business.id, include_archived=include_archived, page=page
    )
    currency = _currency(business)
    return Page[ProductResponse](
        items=[_product(item, currency) for item in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/products",
    status_code=status.HTTP_201_CREATED,
    response_model=ProductResponse,
    summary="Add a product",
)
def create_product(
    body: CreateProductRequest, business: ManagedBusiness, session: DbSession
) -> ProductResponse:
    currency = _currency(business)
    check_amount(body.unit_cost, currency, "unitCost")
    check_amount(body.selling_price, currency, "sellingPrice")
    product = Product(
        business_id=business.id,
        name=body.name,
        unit_cost=body.unit_cost,
        selling_price=body.selling_price,
    )
    add_item(session, product, "product")
    return _product(product, currency)


@router.patch(
    "/products/{product_id}", response_model=ProductResponse, summary="Edit or archive a product"
)
def update_product(
    product_id: uuid.UUID, body: UpdateProductRequest, business: ManagedBusiness, session: DbSession
) -> ProductResponse:
    currency = _currency(business)
    product = get_item(session, Product, business.id, product_id, "product")
    if body.name is not None:
        product.name = body.name
    if body.unit_cost is not None:
        if product.components:
            message = "This product's unit cost is the sum of its cost components; edit those."
            raise UnprocessableError(
                message, details=[{"field": "unitCost", "message": message, "type": "invalid"}]
            )
        check_amount(body.unit_cost, currency, "unitCost")
        product.unit_cost = body.unit_cost
    if "selling_price" in body.model_fields_set:
        check_amount(body.selling_price, currency, "sellingPrice")
        product.selling_price = body.selling_price
    set_archived(product, body.archived)
    commit_unique(session, "product")
    return _product(product, currency)


@router.put(
    "/products/{product_id}/components",
    response_model=ProductResponse,
    summary="Set a product's unit cost components",
)
def set_components(
    product_id: uuid.UUID, body: ComponentsRequest, business: ManagedBusiness, session: DbSession
) -> ProductResponse:
    currency = _currency(business)
    product = get_item(session, Product, business.id, product_id, "product")
    for index, component in enumerate(body.components):
        check_amount(component.amount, currency, f"components.{index}.amount")
    product.components = [
        ProductCostComponent(
            business_id=business.id, name=c.name, kind=c.kind, amount=c.amount, position=index
        )
        for index, c in enumerate(body.components)
    ]
    if body.components:
        product.unit_cost = sum((c.amount for c in body.components), Decimal(0))
    commit_unique(session, "product")
    session.refresh(product)
    return _product(product, currency)


# --- Services (service mode) ---------------------------------------------------------------


def _service(service: Service, currency: str) -> ServiceResponse:
    return ServiceResponse(
        **_base(service),
        billing_pattern=service.billing_pattern,
        default_rate=format_amount(service.default_rate, currency),
        direct_cost_percent=format_percent(service.direct_cost_percent),
    )


@router.get("/services", response_model=Page[ServiceResponse], summary="List services")
def list_services(
    business: CurrentBusiness,
    session: DbSession,
    page: Paging,
    include_archived: IncludeArchived = False,
) -> Page[ServiceResponse]:
    items, total = list_items(
        session, Service, business.id, include_archived=include_archived, page=page
    )
    currency = _currency(business)
    return Page[ServiceResponse](
        items=[_service(item, currency) for item in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/services",
    status_code=status.HTTP_201_CREATED,
    response_model=ServiceResponse,
    summary="Add a service",
)
def create_service(
    body: CreateServiceRequest, business: ManagedBusiness, session: DbSession
) -> ServiceResponse:
    currency = _currency(business)
    check_amount(body.default_rate, currency, "defaultRate")
    service = Service(
        business_id=business.id,
        name=body.name,
        billing_pattern=body.billing_pattern,
        default_rate=body.default_rate,
        direct_cost_percent=body.direct_cost_percent,
    )
    add_item(session, service, "service")
    return _service(service, currency)


@router.patch(
    "/services/{service_id}", response_model=ServiceResponse, summary="Edit or archive a service"
)
def update_service(
    service_id: uuid.UUID, body: UpdateServiceRequest, business: ManagedBusiness, session: DbSession
) -> ServiceResponse:
    currency = _currency(business)
    service = get_item(session, Service, business.id, service_id, "service")
    sent = body.model_fields_set
    if body.name is not None:
        service.name = body.name
    if body.billing_pattern is not None:
        service.billing_pattern = body.billing_pattern
    if "default_rate" in sent:
        check_amount(body.default_rate, currency, "defaultRate")
        service.default_rate = body.default_rate
    if "direct_cost_percent" in sent:
        service.direct_cost_percent = body.direct_cost_percent
    set_archived(service, body.archived)
    commit_unique(session, "service")
    return _service(service, currency)


# --- Name-only lists: sales channels (product mode) and clients (service mode) ------------


def _register_named_list(path: str, model: type[Client], label: str) -> None:
    def list_named(
        business: CurrentBusiness,
        session: DbSession,
        page: Paging,
        include_archived: IncludeArchived = False,
    ) -> Page[ListItemResponse]:
        items, total = list_items(
            session, model, business.id, include_archived=include_archived, page=page
        )
        return Page[ListItemResponse](
            items=[ListItemResponse.model_validate(item) for item in items],
            total=total,
            limit=page.limit,
            offset=page.offset,
        )

    def create_named(
        body: NamedItemRequest, business: ManagedBusiness, session: DbSession
    ) -> ListItemResponse:
        item = model(business_id=business.id, name=body.name)
        add_item(session, item, label)
        return ListItemResponse.model_validate(item)

    def update_named(
        item_id: uuid.UUID,
        body: UpdateNamedItemRequest,
        business: ManagedBusiness,
        session: DbSession,
    ) -> ListItemResponse:
        item = get_item(session, model, business.id, item_id, label)
        if body.name is not None:
            item.name = body.name
        set_archived(item, body.archived)
        commit_unique(session, label)
        return ListItemResponse.model_validate(item)

    router.add_api_route(
        path,
        list_named,
        methods=["GET"],
        response_model=Page[ListItemResponse],
        summary=f"List {label}s",
    )
    router.add_api_route(
        path,
        create_named,
        methods=["POST"],
        status_code=status.HTTP_201_CREATED,
        response_model=ListItemResponse,
        summary=f"Add a {label}",
    )
    router.add_api_route(
        f"{path}/{{item_id}}",
        update_named,
        methods=["PATCH"],
        response_model=ListItemResponse,
        summary=f"Rename or archive a {label}",
    )


_register_named_list("/clients", Client, "client")


# --- Sales channels (product mode), with their usual fee for planned margins ---------------


def _channel(channel: SalesChannel, currency: str) -> ChannelResponse:
    return ChannelResponse(
        **_base(channel),
        fee_percent=format_percent(channel.fee_percent),
        fee_fixed=format_amount(channel.fee_fixed, currency),
    )


@router.get("/sales-channels", response_model=Page[ChannelResponse], summary="List sales channels")
def list_channels(
    business: CurrentBusiness,
    session: DbSession,
    page: Paging,
    include_archived: IncludeArchived = False,
) -> Page[ChannelResponse]:
    items, total = list_items(
        session, SalesChannel, business.id, include_archived=include_archived, page=page
    )
    currency = _currency(business)
    return Page[ChannelResponse](
        items=[_channel(item, currency) for item in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/sales-channels",
    status_code=status.HTTP_201_CREATED,
    response_model=ChannelResponse,
    summary="Add a sales channel",
)
def create_channel(
    body: CreateChannelRequest, business: ManagedBusiness, session: DbSession
) -> ChannelResponse:
    currency = _currency(business)
    check_amount(body.fee_fixed, currency, "feeFixed")
    channel = SalesChannel(
        business_id=business.id,
        name=body.name,
        fee_percent=body.fee_percent,
        fee_fixed=body.fee_fixed,
    )
    add_item(session, channel, "sales channel")
    return _channel(channel, currency)


@router.patch(
    "/sales-channels/{item_id}",
    response_model=ChannelResponse,
    summary="Edit or archive a sales channel",
)
def update_channel(
    item_id: uuid.UUID, body: UpdateChannelRequest, business: ManagedBusiness, session: DbSession
) -> ChannelResponse:
    currency = _currency(business)
    channel = get_item(session, SalesChannel, business.id, item_id, "sales channel")
    if body.name is not None:
        channel.name = body.name
    if "fee_percent" in body.model_fields_set:
        channel.fee_percent = body.fee_percent
    if "fee_fixed" in body.model_fields_set:
        check_amount(body.fee_fixed, currency, "feeFixed")
        channel.fee_fixed = body.fee_fixed
    set_archived(channel, body.archived)
    commit_unique(session, "sales channel")
    return _channel(channel, currency)


# --- Projects (service mode) ---------------------------------------------------------------


def _check_client(session: DbSession, business: Business, client_id: uuid.UUID | None) -> None:
    if client_id is not None:
        get_item(session, Client, business.id, client_id, "client")


@router.get("/projects", response_model=Page[ProjectResponse], summary="List projects")
def list_projects(
    business: CurrentBusiness,
    session: DbSession,
    page: Paging,
    include_archived: IncludeArchived = False,
) -> Page[ProjectResponse]:
    items, total = list_items(
        session, Project, business.id, include_archived=include_archived, page=page
    )
    return Page[ProjectResponse](
        items=[ProjectResponse.model_validate(item) for item in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/projects",
    status_code=status.HTTP_201_CREATED,
    response_model=ProjectResponse,
    summary="Add a project",
)
def create_project(
    body: CreateProjectRequest, business: ManagedBusiness, session: DbSession
) -> ProjectResponse:
    _check_client(session, business, body.client_id)
    project = Project(
        business_id=business.id, name=body.name, client_id=body.client_id, headcount=body.headcount
    )
    add_item(session, project, "project")
    return ProjectResponse.model_validate(project)


@router.patch(
    "/projects/{project_id}", response_model=ProjectResponse, summary="Edit or archive a project"
)
def update_project(
    project_id: uuid.UUID, body: UpdateProjectRequest, business: ManagedBusiness, session: DbSession
) -> ProjectResponse:
    project = get_item(session, Project, business.id, project_id, "project")
    if body.name is not None:
        project.name = body.name
    if "client_id" in body.model_fields_set:
        _check_client(session, business, body.client_id)
        project.client_id = body.client_id
    if "headcount" in body.model_fields_set:
        project.headcount = body.headcount
    set_archived(project, body.archived)
    commit_unique(session, "project")
    return ProjectResponse.model_validate(project)
