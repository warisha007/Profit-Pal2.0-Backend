"""CSV exports of the business's records, and a full ZIP export. Every export is audited."""

import io
import json
import zipfile
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentBusiness, CurrentUser, DbSession
from app.core.exceptions import NotFoundError
from app.modules.audit.service import record
from app.modules.billing import entitlements
from app.modules.businesses.models import Business, TaxRate
from app.modules.businesses.service import require_profile
from app.modules.catalog.models import (
    Client,
    Product,
    ProductCostComponent,
    Project,
    SalesChannel,
    Service,
)
from app.modules.categories.models import Category, CategoryKind
from app.modules.exports.csv_safe import to_csv
from app.modules.orders.models import SalesOrder
from app.modules.security import service as security
from app.modules.security.models import Severity
from app.modules.transactions.models import RecurringTemplate, Transaction
from app.modules.transactions.service import Filters, business_today, filtered_query
from app.modules.users.models import User
from app.shared.money import format_amount

router = APIRouter(prefix="/exports", tags=["exports"])

Exporter = Callable[[Session, Business], tuple[list[str], Iterable[list[object]]]]


def _money(value: Any, currency: str) -> str:
    return "" if value is None else format_amount(value, currency)


def _category_names(session: Session, business: Business) -> dict[Any, str]:
    return dict(
        session.execute(
            select(Category.id, Category.name).where(Category.business_id == business.id)
        )
        .tuples()
        .all()
    )


def _transactions(
    session: Session, business: Business, filters: Filters
) -> tuple[list[str], list[list[Any]]]:
    names = _category_names(session, business)
    query = filtered_query(business, filters, business_today(business)).order_by(
        Transaction.occurred_on, Transaction.created_at
    )
    header = [
        "Date",
        "Type",
        "Category",
        "Amount",
        "Currency",
        "Description",
        "Counterparty",
        "Payment status",
        "Paid so far",
        "Due date",
        "Quantity",
        "Status",
        "Source",
        "Archived at",
        "Created at",
        "ID",
    ]
    rows = [
        [
            t.occurred_on,
            t.kind.value,
            names.get(t.category_id, ""),
            _money(t.amount, t.currency),
            t.currency,
            t.description,
            t.counterparty,
            t.payment_status.value,
            _money(t.amount_paid, t.currency),
            t.due_on,
            "" if t.quantity is None else f"{t.quantity.normalize():f}",
            t.status.value,
            t.source.value,
            t.archived_at,
            t.created_at,
            t.id,
        ]
        for t in session.scalars(query)
    ]
    return header, rows


def _list_export(
    model: type[Any], extra: Callable[[Any, str], list[object]], extra_header: list[str]
) -> Exporter:
    def export(session: Session, business: Business) -> tuple[list[str], Iterable[list[object]]]:
        currency = require_profile(business).base_currency
        items = session.scalars(
            select(model).where(model.business_id == business.id).order_by(model.name_key)
        )
        header = ["Name", *extra_header, "Archived at", "Created at", "ID"]
        return header, (
            [i.name, *extra(i, currency), i.archived_at, i.created_at, i.id] for i in items
        )

    return export


def _components(session: Session, business: Business) -> tuple[list[str], Iterable[list[object]]]:
    currency = require_profile(business).base_currency
    rows = session.execute(
        select(Product.name, ProductCostComponent)
        .join(Product, Product.id == ProductCostComponent.product_id)
        .where(ProductCostComponent.business_id == business.id)
        .order_by(Product.name_key, ProductCostComponent.position)
    ).tuples()
    header = ["Product", "Component", "Type", "Amount per unit", "Product ID"]
    return header, (
        [name, c.name, c.kind.value, _money(c.amount, currency), c.product_id] for name, c in rows
    )


def _orders(session: Session, business: Business) -> tuple[list[str], Iterable[list[object]]]:
    """One row per order line; order-level amounts are on the order's first line."""
    currency = require_profile(business).base_currency
    products = dict(
        session.execute(select(Product.id, Product.name).where(Product.business_id == business.id))
        .tuples()
        .all()
    )
    orders = session.scalars(
        select(SalesOrder)
        .where(SalesOrder.business_id == business.id)
        .order_by(SalesOrder.occurred_on, SalesOrder.order_number)
    )
    header = [
        "Order",
        "Date",
        "Status",
        "Customer",
        "Payment",
        "Product",
        "Quantity",
        "Unit price",
        "Discount",
        "Shipping charged",
        "Shipping cost",
        "Fee",
        "Channel ID",
        "Order ID",
    ]

    def rows() -> Iterable[list[object]]:
        for order in orders:
            for index, line in enumerate(order.lines):
                first = index == 0
                yield [
                    order.order_number,
                    order.occurred_on,
                    order.status.value,
                    order.customer,
                    order.payment_status.value,
                    products.get(line.product_id, ""),
                    f"{line.quantity.normalize():f}",
                    _money(line.unit_price, currency),
                    _money(line.discount, currency),
                    _money(order.shipping_charged, currency) if first else None,
                    _money(order.shipping_cost, currency) if first else None,
                    _money(order.fee, currency) if first else None,
                    order.sales_channel_id,
                    order.id,
                ]

    return header, rows()


def _templates(session: Session, business: Business) -> tuple[list[str], Iterable[list[object]]]:
    names = _category_names(session, business)
    items = session.scalars(
        select(RecurringTemplate).where(RecurringTemplate.business_id == business.id)
    )
    header = [
        "Name",
        "Type",
        "Category",
        "Amount",
        "Frequency",
        "Start",
        "Next",
        "End",
        "Active",
        "Archived at",
        "ID",
    ]
    return header, (
        [
            t.name,
            t.kind.value,
            names.get(t.category_id, ""),
            _money(t.amount, t.currency),
            t.frequency.value,
            t.start_on,
            t.next_on,
            t.end_on,
            t.active,
            t.archived_at,
            t.id,
        ]
        for t in items
    )


EXPORTS: dict[str, Exporter] = {
    "categories": _list_export(Category, lambda c, _: [c.kind.value], ["Type"]),
    "products": _list_export(
        Product,
        lambda p, cur: [_money(p.unit_cost, cur), _money(p.selling_price, cur)],
        ["Cost per unit", "Selling price"],
    ),
    "services": _list_export(
        Service,
        lambda s, cur: [
            s.billing_pattern.value,
            _money(s.default_rate, cur),
            s.direct_cost_percent,
        ],
        ["Billing", "Rate", "Direct cost %"],
    ),
    "clients": _list_export(Client, lambda _c, _cur: [], []),
    "projects": _list_export(
        Project, lambda p, _cur: [p.client_id, p.headcount], ["Client ID", "Headcount"]
    ),
    "sales-channels": _list_export(
        SalesChannel,
        lambda c, cur: [
            None if c.fee_percent is None else f"{c.fee_percent.normalize():f}",
            _money(c.fee_fixed, cur),
        ],
        ["Fee %", "Fee per order"],
    ),
    "product-cost-components": _components,
    "sales-orders": _orders,
    "tax-rates": _list_export(TaxRate, lambda t, _cur: [f"{t.rate.normalize():f}"], ["Rate %"]),
    "recurring-templates": _templates,
}


def _audit(session: Session, business: Business, user: User, what: str, rows: int) -> None:
    record(
        session,
        business_id=business.id,
        entity_type="export",
        entity_id=business.id,
        action="exported",
        actor_id=user.id,
        after={"what": what, "rows": rows},
    )
    # Data export history for platform security review (no data, just what and how much).
    security.record(
        session,
        "data_exported",
        Severity.INFO,
        user=user,
        commit=False,
        business=str(business.id),
        what=what,
        rows=rows,
    )
    session.commit()


def _download(content: str | bytes, file_name: str, media_type: str) -> Response:
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{file_name}"'},
    )


@router.get(
    "/transactions.csv",
    response_class=Response,
    summary="Transactions as CSV (same filters as the list)",
)
def export_transactions(
    business: CurrentBusiness,
    user: CurrentUser,
    session: DbSession,
    date_from: Annotated[date | None, Query(alias="dateFrom")] = None,
    date_to: Annotated[date | None, Query(alias="dateTo")] = None,
    kind: Annotated[list[CategoryKind] | None, Query()] = None,
    include_archived: Annotated[bool, Query(alias="includeArchived")] = False,
) -> Response:
    entitlements.check_limit(session, business, "reports")
    filters = Filters(
        date_from=date_from, date_to=date_to, kinds=kind or [], include_archived=include_archived
    )
    header, rows = _transactions(session, business, filters)
    _audit(session, business, user, "transactions", len(rows))
    return _download(to_csv(header, rows), "transactions.csv", "text/csv; charset=utf-8")


@router.get("/full.zip", response_class=Response, summary="Everything, as one ZIP of CSV files")
def export_everything(business: CurrentBusiness, user: CurrentUser, session: DbSession) -> Response:
    profile = require_profile(business)
    buffer = io.BytesIO()
    total = 0
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "business.json",
            json.dumps(
                {
                    "name": business.name,
                    "businessType": business.business_type.value,
                    "country": profile.country_code,
                    "timezone": profile.timezone,
                    "baseCurrency": profile.base_currency,
                    "fiscalYearStartMonth": profile.fiscal_year_start_month,
                    "exportedAt": datetime.now(UTC).isoformat(),
                },
                indent=2,
            ),
        )
        header, rows = _transactions(session, business, Filters(include_archived=True))
        archive.writestr("transactions.csv", to_csv(header, rows))
        total += len(rows)
        for name, exporter in EXPORTS.items():
            header, items = exporter(session, business)
            listed = list(items)
            archive.writestr(f"{name}.csv", to_csv(header, listed))
            total += len(listed)
    _audit(session, business, user, "everything", total)
    return _download(buffer.getvalue(), "profit-pal-export.zip", "application/zip")


@router.get("/{resource}.csv", response_class=Response, summary="A setup list as CSV")
def export_list(
    resource: str, business: CurrentBusiness, user: CurrentUser, session: DbSession
) -> Response:
    exporter = EXPORTS.get(resource)
    if exporter is None:
        raise NotFoundError("Unknown export.")
    entitlements.check_limit(session, business, "reports")
    header, items = exporter(session, business)
    rows = list(items)
    _audit(session, business, user, resource, len(rows))
    return _download(to_csv(header, rows), f"{resource}.csv", "text/csv; charset=utf-8")
