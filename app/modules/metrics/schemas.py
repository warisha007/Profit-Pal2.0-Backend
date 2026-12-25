"""API shapes of the engine's results (camelCase; Decimal values are sent as strings)."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from app.engine.models import AllocationBasis, Basis, Dimension, Source, Unit
from app.shared.money import AmountInput
from app.shared.schemas import ApiSchema, RequestSchema


class FigureResponse(ApiSchema):
    label: str
    value: Decimal | None
    unit: Unit
    note: str | None
    source: Source
    filters: dict[str, str]  # transaction filters listing the records behind it


class MetricResponse(ApiSchema):
    key: str
    label: str
    family: str
    definition: str
    formula_id: str
    formula: str
    value: Decimal | None
    unit: Unit
    basis: Basis
    estimate: bool
    unavailable_reason: str | None
    inputs: list[FigureResponse]
    included: list[FigureResponse]
    excluded: list[FigureResponse]
    warnings: list[str]
    calc_version: str
    drilldown: dict[str, str]  # transaction filters that list exactly its records


class ItemRowResponse(ApiSchema):
    id: uuid.UUID
    name: str
    dimension: Dimension
    metrics: list[MetricResponse]
    breakdown: list[FigureResponse]
    planned: list[FigureResponse]


class OverheadResponse(ApiSchema):
    target: Dimension
    basis: AllocationBasis
    rule: str
    is_default: bool
    pool: list[FigureResponse]
    pool_total: Decimal
    allocated: list[FigureResponse]
    allocated_total: Decimal
    unallocated_total: Decimal
    items_profit_total: Decimal
    reconciliation: list[FigureResponse]
    operating_profit: Decimal


class CheckResponse(ApiSchema):
    key: str
    label: str
    passed: bool
    value: Decimal | None
    unit: Unit
    message: str


class DataQualityResponse(ApiSchema):
    checks: list[CheckResponse]
    passed: bool
    show_banner: bool
    warnings: list[str]


class ReportResponse(ApiSchema):
    calc_version: str
    currency: str
    date_from: date
    date_to: date
    basis: Basis
    metrics: list[MetricResponse]
    products: list[ItemRowResponse]
    services: list[ItemRowResponse]
    clients: list[ItemRowResponse]
    projects: list[ItemRowResponse]
    channels: list[ItemRowResponse]
    overhead: OverheadResponse | None
    data_quality: DataQualityResponse


class BalanceCheckRequest(RequestSchema):
    checked_on: date
    balance: AmountInput  # may be negative (overdrawn)


class BalanceCheckResponse(ApiSchema):
    id: uuid.UUID
    checked_on: date
    balance: str
    created_at: datetime


class BucketResponse(ApiSchema):
    date_from: date
    date_to: date
    label: str
    values: dict[str, Decimal]


class TrendsResponse(ApiSchema):
    calc_version: str
    currency: str
    granularity: str
    buckets: list[BucketResponse]
