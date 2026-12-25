"""Engine inputs and outputs. The engine has its own enums (same values as the database ones) so it
depends on nothing outside this package."""

import uuid
from datetime import date
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Kind(StrEnum):
    INCOME = "income"
    COST_OF_SALES = "cost_of_sales"
    EXPENSE = "expense"


class Role(StrEnum):
    REFUND = "refund"
    DISCOUNT = "discount"
    OTHER_INCOME = "other_income"
    PAYMENT_FEE = "payment_fee"
    SHIPPING = "shipping"
    PACKAGING = "packaging"
    MARKETING = "marketing"
    RENT = "rent"
    SALARIES = "salaries"
    UTILITIES = "utilities"
    DEPRECIATION = "depreciation"
    INTEREST = "interest"
    INCOME_TAX = "income_tax"
    TAX_PAYMENT = "tax_payment"
    LOAN_REPAYMENT = "loan_repayment"
    EQUIPMENT = "equipment"
    OWNER_DRAWINGS = "owner_drawings"
    UNCATEGORISED = "uncategorised"


class Behaviour(StrEnum):
    FIXED = "fixed"
    VARIABLE = "variable"


class Payment(StrEnum):
    PAID = "paid"
    UNPAID = "unpaid"
    PARTIAL = "partial"


class Mode(StrEnum):
    PRODUCT = "product"
    SERVICE = "service"


class Basis(StrEnum):
    SALES_DATE = "sales_date"
    INVOICED = "invoiced"
    CASH = "cash"
    SNAPSHOT = "snapshot"  # a position at a date (receivables, cash balance)
    SETTINGS = "settings"  # from configured prices and costs


class Dimension(StrEnum):
    """What profit can be broken down by."""

    PRODUCT = "product"
    SERVICE = "service"
    CLIENT = "client"
    PROJECT = "project"
    CHANNEL = "channel"


class AllocationBasis(StrEnum):
    REVENUE = "revenue"  # item's share of net revenue
    HOURS = "hours"  # item's share of hours sold (quantity on hourly services)
    HEADCOUNT = "headcount"  # project's share of headcount
    MANUAL = "manual"  # a percentage per item


class ComponentKind(StrEnum):
    MATERIAL = "material"
    LABOUR = "labour"
    PACKAGING = "packaging"
    SHIPPING = "shipping"
    FEE = "fee"
    OTHER = "other"


class Source(StrEnum):
    RECORDS = "records"  # transactions (see `filters`)
    SETTINGS = "settings"  # a configured price, cost or rule
    CALCULATED = "calculated"


class Unit(StrEnum):
    MONEY = "money"
    PERCENT = "percent"
    RATIO = "ratio"
    COUNT = "count"
    QUANTITY = "quantity"
    DAYS = "days"


class Line(_Model):
    """One posted, unarchived transaction."""

    id: uuid.UUID
    kind: Kind
    category: str
    category_id: uuid.UUID | None = None
    role: Role | None = None
    behaviour: Behaviour | None = None
    amount: Decimal = Field(ge=0)  # what was paid or received, tax included
    currency: str
    fx_rate: Decimal | None = Field(default=None, gt=0)  # base currency per 1 unit of `currency`
    tax_rate: Decimal | None = Field(default=None, ge=0, le=100)  # percent, inside the amount
    occurred_on: date
    payment: Payment = Payment.PAID
    amount_paid: Decimal | None = None  # partial payments only
    paid_on: date | None = None  # None: paid on `occurred_on`
    due_on: date | None = None
    quantity: Decimal | None = None
    product_id: uuid.UUID | None = None
    service_id: uuid.UUID | None = None
    client_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    channel_id: uuid.UUID | None = None
    order_id: uuid.UUID | None = None
    possible_duplicate: bool = False


class Component(_Model):
    name: str
    kind: ComponentKind
    amount: Decimal = Field(ge=0)  # per unit


class Product(_Model):
    id: uuid.UUID
    name: str
    unit_cost: Decimal  # the sum of `components` when there are any
    selling_price: Decimal | None = None
    components: list[Component] = Field(default_factory=list)


class Named(_Model):
    id: uuid.UUID
    name: str


class Service(Named):
    hourly: bool = False


class Project(Named):
    client_id: uuid.UUID | None = None
    headcount: Decimal | None = Field(default=None, ge=0)


class Channel(Named):
    fee_percent: Decimal | None = Field(default=None, ge=0, le=100)
    fee_fixed: Decimal | None = Field(default=None, ge=0)  # per order


class AllocationRule(_Model):
    """How fixed costs not linked to any item (the overhead pool) are shared out."""

    basis: AllocationBasis = AllocationBasis.REVENUE
    target: Dimension = Dimension.PRODUCT
    # Only these categories form the pool; empty = every unlinked fixed cost.
    category_ids: list[uuid.UUID] = Field(default_factory=list)
    manual: dict[uuid.UUID, Decimal] = Field(default_factory=dict)  # item -> percent
    is_default: bool = False


class BalanceCheck(_Model):
    checked_on: date
    balance: Decimal


class EngineInput(_Model):
    currency: str
    currency_decimals: int = Field(ge=0, le=4)
    mode: Mode
    date_from: date
    date_to: date
    today: date
    lines: list[Line] = Field(default_factory=list)
    products: list[Product] = Field(default_factory=list)
    services: list[Service] = Field(default_factory=list)
    clients: list[Named] = Field(default_factory=list)
    projects: list[Project] = Field(default_factory=list)
    channels: list[Channel] = Field(default_factory=list)
    allocation: AllocationRule | None = None  # None: revenue share to products / projects
    opening_cash: Decimal | None = None
    opening_date: date | None = None
    balance_check: BalanceCheck | None = None
    draft_count: int = 0
    target_margin: Decimal = Field(default=Decimal(30), ge=0, lt=100)  # percent, for target price


class Figure(_Model):
    """A labelled number shown inside a result (an input, or an included/excluded item)."""

    label: str
    value: Decimal | None
    unit: Unit = Unit.MONEY
    note: str | None = None
    source: Source = Source.CALCULATED
    # Transaction filters that list exactly the records behind this figure (records source).
    filters: dict[str, str] = Field(default_factory=dict)


class MetricResult(_Model):
    key: str
    label: str
    family: str
    definition: str
    formula_id: str
    formula: str
    value: Decimal | None  # rounded per the rounding policy; None = not available
    unit: Unit
    basis: Basis
    estimate: bool = False
    unavailable_reason: str | None = None
    inputs: list[Figure] = Field(default_factory=list)
    included: list[Figure] = Field(default_factory=list)
    excluded: list[Figure] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    calc_version: str
    # Transaction filters that list exactly the records behind the value (empty: not listable).
    drilldown: dict[str, str] = Field(default_factory=dict)


class ItemRow(_Model):
    """One product, service, client, project or channel with its own figures."""

    id: uuid.UUID
    name: str
    dimension: Dimension
    metrics: list[MetricResult]
    # From revenue down to profit; every line is a record total, a setting or a calculation.
    breakdown: list[Figure] = Field(default_factory=list)
    planned: list[Figure] = Field(default_factory=list)  # products: from price and unit costs


class Overhead(_Model):
    """The overhead rule and where every cost not on an item went."""

    target: Dimension
    basis: AllocationBasis
    rule: str  # the rule in words, shown wherever allocated overhead is
    is_default: bool
    pool: list[Figure]  # the costs being shared
    pool_total: Decimal
    allocated: list[Figure]  # per item
    allocated_total: Decimal
    unallocated_total: Decimal
    items_profit_total: Decimal  # the profit of every item of the target dimension
    # items_profit_total + these lines = operating_profit (unlinked revenue, cost differences, ...)
    reconciliation: list[Figure]
    operating_profit: Decimal


class Check(_Model):
    key: str
    label: str
    passed: bool
    value: Decimal | None
    unit: Unit
    message: str


class DataQuality(_Model):
    checks: list[Check]
    passed: bool  # all checks pass: net profit is no longer an estimate
    show_banner: bool
    warnings: list[str]


class Report(_Model):
    calc_version: str
    currency: str
    date_from: date
    date_to: date
    basis: Basis
    metrics: list[MetricResult]
    products: list[ItemRow]
    services: list[ItemRow] = Field(default_factory=list)
    clients: list[ItemRow]
    projects: list[ItemRow]
    channels: list[ItemRow] = Field(default_factory=list)
    overhead: Overhead | None = None
    data_quality: DataQuality
