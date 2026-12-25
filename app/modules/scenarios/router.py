# ruff: noqa: E501
"""Scenarios (what-if, never touching actual records) and budgets with variance."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Query, status
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.api.dependencies import (
    CurrentBusiness,
    CurrentUser,
    DbSession,
    ManagedBusiness,
    require_feature,
)
from app.core.exceptions import UnprocessableError
from app.modules.businesses.service import require_profile
from app.modules.categories.models import Category
from app.modules.metrics.router import report_period
from app.modules.scenarios.models import Budget, Scenario
from app.modules.scenarios.service import Assumptions, ScenarioResult, run
from app.modules.transactions.models import Transaction, TransactionStatus
from app.shared.lists import get_item
from app.shared.money import NonNegativeAmountInput, check_amount, format_amount
from app.shared.schemas import ApiSchema, ItemName, RequestSchema

router = APIRouter(tags=["scenarios"], dependencies=[require_feature("scenarios")])
MAX_SCENARIOS = 100


class ScenarioRequest(RequestSchema):
    name: ItemName
    date_from: date
    date_to: date
    assumptions: Assumptions


class RunRequest(RequestSchema):
    date_from: date
    date_to: date
    assumptions: Assumptions


class ScenarioResponse(ApiSchema):
    id: uuid.UUID
    name: str
    date_from: date
    date_to: date
    assumptions: Assumptions
    created_at: datetime
    updated_at: datetime


def _period(business: Any, start: date, end: date) -> tuple[date, date]:
    return report_period(business, start, end)


def _response(s: Scenario) -> ScenarioResponse:
    return ScenarioResponse(
        id=s.id,
        name=s.name,
        date_from=s.date_from,
        date_to=s.date_to,
        assumptions=Assumptions.model_validate(s.assumptions),
        created_at=s.created_at,
        updated_at=s.updated_at,
    )


@router.post(
    "/scenarios/run",
    response_model=ScenarioResult,
    summary="Run assumptions without saving (reads actual records only)",
)
def run_unsaved(body: RunRequest, business: CurrentBusiness, session: DbSession) -> ScenarioResult:
    start, end = _period(business, body.date_from, body.date_to)
    return run(session, business, start, end, body.assumptions)


@router.get("/scenarios", response_model=list[ScenarioResponse], summary="Saved scenarios")
def list_scenarios(business: CurrentBusiness, session: DbSession) -> list[ScenarioResponse]:
    items = session.scalars(
        select(Scenario)
        .where(Scenario.business_id == business.id, Scenario.archived_at.is_(None))
        .order_by(Scenario.updated_at.desc())
    )
    return [_response(s) for s in items]


@router.post(
    "/scenarios",
    status_code=status.HTTP_201_CREATED,
    response_model=ScenarioResponse,
    summary="Save a scenario",
)
def create_scenario(
    body: ScenarioRequest, business: ManagedBusiness, user: CurrentUser, session: DbSession
) -> ScenarioResponse:
    count = session.scalar(
        select(func.count()).where(
            Scenario.business_id == business.id, Scenario.archived_at.is_(None)
        )
    )
    if (count or 0) >= MAX_SCENARIOS:
        raise UnprocessableError(
            f"You can keep at most {MAX_SCENARIOS} scenarios. Delete one first."
        )
    start, end = _period(business, body.date_from, body.date_to)
    scenario = Scenario(
        business_id=business.id,
        name=body.name,
        date_from=start,
        date_to=end,
        assumptions=body.assumptions.model_dump(mode="json"),
        created_by=user.id,
    )
    session.add(scenario)
    session.commit()
    session.refresh(scenario)
    return _response(scenario)


@router.put(
    "/scenarios/{scenario_id}", response_model=ScenarioResponse, summary="Change a scenario"
)
def update_scenario(
    scenario_id: uuid.UUID, body: ScenarioRequest, business: ManagedBusiness, session: DbSession
) -> ScenarioResponse:
    scenario = get_item(session, Scenario, business.id, scenario_id, "scenario")
    start, end = _period(business, body.date_from, body.date_to)
    scenario.name, scenario.date_from, scenario.date_to = body.name, start, end
    scenario.assumptions = body.assumptions.model_dump(mode="json")
    session.commit()
    session.refresh(scenario)
    return _response(scenario)


@router.delete(
    "/scenarios/{scenario_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a scenario"
)
def delete_scenario(scenario_id: uuid.UUID, business: ManagedBusiness, session: DbSession) -> None:
    scenario = get_item(session, Scenario, business.id, scenario_id, "scenario")
    scenario.archived_at = datetime.now(UTC)
    session.commit()


@router.get(
    "/scenarios/{scenario_id}/result",
    response_model=ScenarioResult,
    summary="A saved scenario vs actual",
)
def scenario_result(
    scenario_id: uuid.UUID, business: CurrentBusiness, session: DbSession
) -> ScenarioResult:
    scenario = get_item(session, Scenario, business.id, scenario_id, "scenario")
    return run(
        session,
        business,
        scenario.date_from,
        scenario.date_to,
        Assumptions.model_validate(scenario.assumptions),
    )


# --- Budgets ----------------------------------------------------------------------------


class BudgetItem(RequestSchema):
    category_id: uuid.UUID
    amount: NonNegativeAmountInput


class BudgetRequest(RequestSchema):
    """Sets the budgets of one month (amount 0 removes a category's budget)."""

    month: date
    items: list[BudgetItem] = Field(max_length=500)


class VarianceRow(ApiSchema):
    category_id: uuid.UUID
    category: str
    kind: str
    budget: str | None
    actual: str
    variance: str | None  # actual - budget
    variance_pct: Decimal | None
    over_budget: bool  # costs above budget, or income below it
    filters: dict[str, str]  # the actual records


class VarianceResponse(ApiSchema):
    date_from: date
    date_to: date
    currency: str
    rows: list[VarianceRow]
    note: str


def _month(day: date) -> date:
    return day.replace(day=1)


@router.put("/budgets", status_code=status.HTTP_204_NO_CONTENT, summary="Set a month's budgets")
def set_budgets(
    body: BudgetRequest, business: ManagedBusiness, user: CurrentUser, session: DbSession
) -> None:
    currency = require_profile(business).base_currency
    month = _month(body.month)
    for index, item in enumerate(body.items):
        check_amount(item.amount, currency, f"items.{index}.amount")
        get_item(session, Category, business.id, item.category_id, "category")
        if item.amount == 0:
            session.query(Budget).filter(
                Budget.business_id == business.id,
                Budget.category_id == item.category_id,
                Budget.month == month,
            ).delete()
            continue
        session.execute(
            insert(Budget)
            .values(
                id=uuid.uuid4(),
                business_id=business.id,
                category_id=item.category_id,
                month=month,
                amount=item.amount,
                updated_by=user.id,
            )
            .on_conflict_do_update(
                constraint="uq_budgets_category_month",
                set_={"amount": item.amount, "updated_by": user.id},
            )
        )
    session.commit()


@router.get(
    "/budgets/variance", response_model=VarianceResponse, summary="Actual vs budget per category"
)
def variance(
    business: CurrentBusiness,
    session: DbSession,
    date_from: Annotated[date | None, Query(alias="dateFrom")] = None,
    date_to: Annotated[date | None, Query(alias="dateTo")] = None,
) -> VarianceResponse:
    start, end = report_period(business, date_from, date_to)
    currency = require_profile(business).base_currency
    budgets = dict(
        session.execute(
            select(Budget.category_id, func.sum(Budget.amount))
            .where(Budget.business_id == business.id, Budget.month.between(_month(start), end))
            .group_by(Budget.category_id)
        )
        .tuples()
        .all()
    )
    actuals = dict(
        session.execute(
            select(Transaction.category_id, func.sum(Transaction.amount))
            .where(
                Transaction.business_id == business.id,
                Transaction.archived_at.is_(None),
                Transaction.status == TransactionStatus.POSTED,
                Transaction.occurred_on.between(start, end),
            )
            .group_by(Transaction.category_id)
        )
        .tuples()
        .all()
    )
    categories = session.scalars(
        select(Category)
        .where(Category.business_id == business.id, Category.id.in_(set(budgets) | set(actuals)))
        .order_by(Category.kind, Category.name_key)
    )
    rows = []
    for category in categories:
        budget, actual = budgets.get(category.id), actuals.get(category.id, Decimal(0))
        diff = None if budget is None else actual - budget
        pct = None if diff is None or not budget else (diff / budget * 100).quantize(Decimal("0.1"))
        income = category.kind.value == "income"
        rows.append(
            VarianceRow(
                category_id=category.id,
                category=category.name,
                kind=category.kind.value,
                budget=format_amount(budget, currency),
                actual=format_amount(actual, currency),
                variance=format_amount(diff, currency),
                variance_pct=pct,
                over_budget=diff is not None and (diff < 0 if income else diff > 0),
                filters={
                    "categoryId": str(category.id),
                    "dateFrom": start.isoformat(),
                    "dateTo": end.isoformat(),
                    "status": "posted",
                },
            )
        )
    return VarianceResponse(
        date_from=start,
        date_to=end,
        currency=currency,
        rows=rows,
        note="Budgets are monthly; for a longer period the months are added up. Actual amounts include any tax inside them.",
    )


@router.get("/budgets", response_model=list[dict[str, str]], summary="A month's budgets")
def list_budgets(
    business: CurrentBusiness, session: DbSession, month: date
) -> list[dict[str, str]]:
    currency = require_profile(business).base_currency
    items = session.scalars(
        select(Budget).where(Budget.business_id == business.id, Budget.month == _month(month))
    )
    return [
        {"categoryId": str(b.category_id), "amount": format_amount(b.amount, currency)}
        for b in items
    ]
