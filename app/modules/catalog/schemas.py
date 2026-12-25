import uuid
from typing import Annotated

from pydantic import Field

from app.engine.models import ComponentKind
from app.modules.catalog.models import BillingPattern
from app.shared.money import NonNegativeAmountInput, PercentInput
from app.shared.schemas import ApiSchema, ItemName, ListItemResponse, RequestSchema

# Amounts are sent and returned as decimal strings in the business's base currency.


MAX_COMPONENTS = 20
ComponentName = Annotated[ItemName, Field(max_length=120)]


class ComponentResponse(ApiSchema):
    name: str
    kind: ComponentKind
    amount: str  # per unit


class ComponentInput(RequestSchema):
    name: ComponentName
    kind: ComponentKind
    amount: NonNegativeAmountInput


class ComponentsRequest(RequestSchema):
    """Replaces all of a product's cost components; its unit cost becomes their sum."""

    components: list[ComponentInput] = Field(max_length=MAX_COMPONENTS)


class ProductResponse(ListItemResponse):
    unit_cost: str
    selling_price: str | None
    components: list[ComponentResponse]


class CreateProductRequest(RequestSchema):
    name: ItemName
    unit_cost: NonNegativeAmountInput
    selling_price: NonNegativeAmountInput | None = None


class UpdateProductRequest(RequestSchema):
    """`null` clears the selling price."""

    name: ItemName | None = None
    unit_cost: NonNegativeAmountInput | None = None
    selling_price: NonNegativeAmountInput | None = None
    archived: bool | None = None


class ServiceResponse(ListItemResponse):
    billing_pattern: BillingPattern
    default_rate: str | None
    direct_cost_percent: str | None


class CreateServiceRequest(RequestSchema):
    name: ItemName
    billing_pattern: BillingPattern
    default_rate: NonNegativeAmountInput | None = None
    direct_cost_percent: PercentInput | None = None


class UpdateServiceRequest(RequestSchema):
    """`null` clears the rate or the direct-cost percentage."""

    name: ItemName | None = None
    billing_pattern: BillingPattern | None = None
    default_rate: NonNegativeAmountInput | None = None
    direct_cost_percent: PercentInput | None = None
    archived: bool | None = None


class NamedItemRequest(RequestSchema):
    name: ItemName


class ChannelResponse(ListItemResponse):
    fee_percent: str | None
    fee_fixed: str | None


class CreateChannelRequest(RequestSchema):
    name: ItemName
    fee_percent: PercentInput | None = None
    fee_fixed: NonNegativeAmountInput | None = None


class UpdateChannelRequest(RequestSchema):
    """`null` clears a fee."""

    name: ItemName | None = None
    fee_percent: PercentInput | None = None
    fee_fixed: NonNegativeAmountInput | None = None
    archived: bool | None = None


class UpdateNamedItemRequest(RequestSchema):
    name: ItemName | None = None
    archived: bool | None = None


Headcount = Annotated[int, Field(ge=0, le=10_000)]


class ProjectResponse(ListItemResponse):
    client_id: uuid.UUID | None
    headcount: int | None


class CreateProjectRequest(RequestSchema):
    name: ItemName
    client_id: uuid.UUID | None = None
    headcount: Headcount | None = None


class UpdateProjectRequest(RequestSchema):
    """`null` unlinks the client or clears the headcount."""

    name: ItemName | None = None
    client_id: uuid.UUID | None = None
    headcount: Headcount | None = None
    archived: bool | None = None
