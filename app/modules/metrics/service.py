"""Loads a business's data into the engine's plain inputs. All the arithmetic is in app/engine."""

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.engine import EngineInput, Report, calculate
from app.engine import models as engine
from app.modules.allocation.models import CostAllocation
from app.modules.businesses.models import Business, TaxRate
from app.modules.businesses.service import require_profile
from app.modules.catalog.models import (
    BillingPattern,
    Client,
    Product,
    Project,
    SalesChannel,
    Service,
)
from app.modules.categories.models import Category
from app.modules.metrics.models import BalanceCheck
from app.modules.transactions.models import PaymentStatus, Transaction, TransactionStatus
from app.modules.transactions.service import business_today
from app.shared.currencies import currency_decimals


def saved_rule(session: Session, business: Business) -> engine.AllocationRule | None:
    rule = session.scalar(select(CostAllocation).where(CostAllocation.business_id == business.id))
    if rule is None:
        return None
    return engine.AllocationRule(
        basis=rule.basis,
        target=rule.target,
        category_ids=[uuid.UUID(c) for c in rule.category_ids],
        manual=rule.manual_percents(),
    )


def latest_balance_check(session: Session, business: Business) -> BalanceCheck | None:
    return session.scalar(
        select(BalanceCheck)
        .where(BalanceCheck.business_id == business.id)
        .order_by(BalanceCheck.checked_on.desc(), BalanceCheck.created_at.desc())
        .limit(1)
    )


def _lines(
    session: Session, business: Business, date_from: date, until: date, opening: date | None
) -> list[engine.Line]:
    """Posted, unarchived transactions the period's figures can need: those dated in the period,
    paid in it, still open, or (for the cash balance) since the opening balance date."""
    profile = require_profile(business)
    relevant = [
        Transaction.occurred_on >= date_from,
        Transaction.paid_on >= date_from,
        Transaction.payment_status != PaymentStatus.PAID,
    ]
    if profile.opening_cash_balance is not None:
        since = opening or date.min
        relevant += [Transaction.occurred_on >= since, Transaction.paid_on >= since]
    rows = session.execute(
        select(Transaction, Category.name, Category.role, Category.behaviour, TaxRate.rate)
        .join(Category, Category.id == Transaction.category_id)
        .outerjoin(TaxRate, TaxRate.id == Transaction.tax_rate_id)
        .where(
            Transaction.business_id == business.id,
            Transaction.archived_at.is_(None),
            Transaction.status == TransactionStatus.POSTED,
            Transaction.occurred_on <= until,
            or_(*relevant),
        )
        .order_by(Transaction.occurred_on, Transaction.id)  # stable input order
    )
    return [
        engine.Line(
            id=t.id,
            kind=engine.Kind(t.kind.value),
            category=name,
            category_id=t.category_id,
            role=role,
            behaviour=behaviour,
            amount=t.amount,
            currency=t.currency,
            tax_rate=rate,
            occurred_on=t.occurred_on,
            payment=engine.Payment(t.payment_status.value),
            amount_paid=t.amount_paid,
            paid_on=t.paid_on,
            due_on=t.due_on,
            quantity=t.quantity,
            product_id=t.product_id,
            service_id=t.service_id,
            client_id=t.client_id,
            project_id=t.project_id,
            channel_id=t.sales_channel_id,
            order_id=t.sales_order_id,
            possible_duplicate=t.duplicate_of_id is not None and not t.duplicate_dismissed,
        )
        for t, name, role, behaviour, rate in rows
    ]


def _listed[M: (Product, Service, Client, Project, SalesChannel)](
    session: Session, model: type[M], business: Business, used: set[uuid.UUID]
) -> list[M]:
    """Active items, plus archived ones that still have transactions in the period."""
    return list(
        session.scalars(
            select(model)
            .where(
                model.business_id == business.id,
                or_(model.archived_at.is_(None), model.id.in_(used)),
            )
            .order_by(model.name_key)
        )
    )


def build_input(
    session: Session,
    business: Business,
    date_from: date,
    date_to: date,
    target_margin: Decimal | None = None,
    allocation: engine.AllocationRule | None = None,
) -> EngineInput:
    """`allocation` previews a rule without saving it; by default the saved rule is used."""
    profile = require_profile(business)
    check = latest_balance_check(session, business)
    until = max(date_to, check.checked_on) if check else date_to
    lines = _lines(session, business, date_from, until, profile.opening_balance_date)
    used = {
        value
        for line in lines
        for value in (
            line.product_id,
            line.service_id,
            line.client_id,
            line.project_id,
            line.channel_id,
        )
        if value is not None
    }
    drafts = session.scalar(
        select(func.count()).where(
            Transaction.business_id == business.id,
            Transaction.archived_at.is_(None),
            Transaction.status == TransactionStatus.DRAFT,
        )
    )
    return EngineInput(
        currency=profile.base_currency,
        currency_decimals=currency_decimals(profile.base_currency),
        mode=engine.Mode(business.business_type.value),
        date_from=date_from,
        date_to=date_to,
        today=business_today(business),
        lines=lines,
        products=[
            engine.Product(
                id=p.id,
                name=p.name,
                unit_cost=p.unit_cost,
                selling_price=p.selling_price,
                components=[
                    engine.Component(name=c.name, kind=c.kind, amount=c.amount)
                    for c in p.components
                ],
            )
            for p in _listed(session, Product, business, used)
        ],
        services=[
            engine.Service(id=s.id, name=s.name, hourly=s.billing_pattern is BillingPattern.HOURLY)
            for s in _listed(session, Service, business, used)
        ],
        clients=[
            engine.Named(id=c.id, name=c.name) for c in _listed(session, Client, business, used)
        ],
        projects=[
            engine.Project(
                id=p.id,
                name=p.name,
                client_id=p.client_id,
                headcount=None if p.headcount is None else Decimal(p.headcount),
            )
            for p in _listed(session, Project, business, used)
        ],
        channels=[
            engine.Channel(id=c.id, name=c.name, fee_percent=c.fee_percent, fee_fixed=c.fee_fixed)
            for c in _listed(session, SalesChannel, business, used)
        ],
        allocation=allocation or saved_rule(session, business),
        opening_cash=profile.opening_cash_balance,
        opening_date=profile.opening_balance_date,
        balance_check=engine.BalanceCheck(checked_on=check.checked_on, balance=check.balance)
        if check
        else None,
        draft_count=drafts or 0,
        target_margin=Decimal(30) if target_margin is None else target_margin,
    )


def report(
    session: Session,
    business: Business,
    date_from: date,
    date_to: date,
    target_margin: Decimal | None = None,
    allocation: engine.AllocationRule | None = None,
) -> Report:
    return calculate(build_input(session, business, date_from, date_to, target_margin, allocation))
