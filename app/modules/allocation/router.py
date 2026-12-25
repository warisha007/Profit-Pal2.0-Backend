"""The overhead allocation rule: how fixed costs not linked to any item are shared out.
Saving is optional (without a rule the default applies); preview shows the effect first."""

import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Query, status
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentBusiness, CurrentUser, DbSession, ManagedBusiness
from app.core.exceptions import UnprocessableError
from app.engine import models as engine
from app.engine.items import VALID_BASES, default_rule
from app.modules.allocation.models import CostAllocation
from app.modules.audit import service as audit
from app.modules.businesses.models import Business, BusinessType
from app.modules.catalog.models import Client, Product, Project, Service
from app.modules.categories.models import Category, CategoryKind
from app.modules.metrics import service as metrics
from app.modules.metrics.router import report_period
from app.modules.metrics.schemas import ItemRowResponse, OverheadResponse
from app.shared.lists import get_item
from app.shared.money import PercentInput
from app.shared.schemas import ApiSchema, RequestSchema

router = APIRouter(prefix="/overhead-rule", tags=["overhead"])

TARGETS = {
    BusinessType.PRODUCT: {engine.Dimension.PRODUCT},
    BusinessType.SERVICE: {
        engine.Dimension.SERVICE,
        engine.Dimension.CLIENT,
        engine.Dimension.PROJECT,
    },
}
ITEM_MODELS: dict[engine.Dimension, type[Product | Service | Client | Project]] = {
    engine.Dimension.PRODUCT: Product,
    engine.Dimension.SERVICE: Service,
    engine.Dimension.CLIENT: Client,
    engine.Dimension.PROJECT: Project,
}
MAX_MANUAL = 200


class ManualShare(ApiSchema):
    item_id: uuid.UUID
    percent: Decimal


class ManualShareInput(RequestSchema):
    item_id: uuid.UUID
    percent: PercentInput


class RuleRequest(RequestSchema):
    basis: engine.AllocationBasis
    target: engine.Dimension
    category_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)  # empty: all
    manual: list[ManualShareInput] = Field(default_factory=list, max_length=MAX_MANUAL)


class RuleResponse(ApiSchema):
    basis: engine.AllocationBasis
    target: engine.Dimension
    category_ids: list[uuid.UUID]
    manual: list[ManualShare]
    is_default: bool


class PreviewResponse(ApiSchema):
    overhead: OverheadResponse
    rows: list[ItemRowResponse]  # the target's items with this rule applied


def _invalid(field: str, message: str) -> UnprocessableError:
    return UnprocessableError(
        message, details=[{"field": field, "message": message, "type": "invalid"}]
    )


def _response(rule: engine.AllocationRule) -> RuleResponse:
    return RuleResponse(
        basis=rule.basis,
        target=rule.target,
        category_ids=rule.category_ids,
        manual=[ManualShare(item_id=k, percent=v) for k, v in rule.manual.items()],
        is_default=rule.is_default,
    )


def _current(session: Session, business: Business) -> engine.AllocationRule:
    return metrics.saved_rule(session, business) or default_rule(
        engine.Mode(business.business_type.value)
    )


def _validated(session: Session, business: Business, body: RuleRequest) -> engine.AllocationRule:
    if body.target not in TARGETS[business.business_type]:
        raise _invalid(
            "target", "Overhead can't be allocated to this kind of item in your business type."
        )
    if body.basis not in VALID_BASES[body.target]:
        raise _invalid("basis", "This basis can't be used for this kind of item.")
    for index, category_id in enumerate(body.category_ids):
        category = get_item(session, Category, business.id, category_id, "category")
        if category.kind is CategoryKind.INCOME:
            raise _invalid(f"categoryIds.{index}", "Only cost categories can be shared out.")
    manual: dict[uuid.UUID, Decimal] = {}
    if body.basis is engine.AllocationBasis.MANUAL:
        for share in body.manual:
            get_item(
                session, ITEM_MODELS[body.target], business.id, share.item_id, body.target.value
            )
            manual[share.item_id] = share.percent
        if sum(manual.values(), Decimal(0)) > 100:
            raise _invalid("manual", "The percentages add up to more than 100%.")
    elif body.manual:
        raise _invalid("manual", "Percentages are only used with the manual basis.")
    return engine.AllocationRule(
        basis=body.basis,
        target=body.target,
        category_ids=list(dict.fromkeys(body.category_ids)),
        manual=manual,
    )


@router.get("", response_model=RuleResponse, summary="The overhead allocation rule")
def get_rule(business: CurrentBusiness, session: DbSession) -> RuleResponse:
    return _response(_current(session, business))


@router.put("", response_model=RuleResponse, summary="Save the overhead allocation rule")
def save_rule(
    body: RuleRequest, business: ManagedBusiness, user: CurrentUser, session: DbSession
) -> RuleResponse:
    rule = _validated(session, business, body)
    before = _response(_current(session, business)).model_dump(mode="json")
    saved = session.scalar(select(CostAllocation).where(CostAllocation.business_id == business.id))
    if saved is None:
        saved = CostAllocation(business_id=business.id, updated_by=user.id)
        session.add(saved)
    saved.basis, saved.target = rule.basis, rule.target
    saved.category_ids = [str(c) for c in rule.category_ids]
    saved.manual = {str(k): str(v) for k, v in rule.manual.items()}
    saved.updated_by = user.id
    session.flush()
    audit.record(
        session,
        business_id=business.id,
        entity_type="overhead_rule",
        entity_id=saved.id,
        action="updated",
        actor_id=user.id,
        before=before,
        after=_response(rule).model_dump(mode="json"),
    )
    session.commit()
    return _response(rule)


@router.delete("", status_code=status.HTTP_204_NO_CONTENT, summary="Go back to the default rule")
def reset_rule(business: ManagedBusiness, user: CurrentUser, session: DbSession) -> None:
    saved = session.scalar(select(CostAllocation).where(CostAllocation.business_id == business.id))
    if saved is None:
        return
    audit.record(
        session,
        business_id=business.id,
        entity_type="overhead_rule",
        entity_id=saved.id,
        action="reset",
        actor_id=user.id,
        before=_response(_current(session, business)).model_dump(mode="json"),
    )
    session.delete(saved)
    session.commit()


@router.post(
    "/preview", response_model=PreviewResponse, summary="See a rule's effect before saving"
)
def preview_rule(
    body: RuleRequest,
    business: CurrentBusiness,
    session: DbSession,
    date_from: Annotated[date | None, Query(alias="dateFrom")] = None,
    date_to: Annotated[date | None, Query(alias="dateTo")] = None,
) -> PreviewResponse:
    rule = _validated(session, business, body)
    start, end = report_period(business, date_from, date_to)
    report = metrics.report(session, business, start, end, allocation=rule)
    rows = {
        engine.Dimension.PRODUCT: report.products,
        engine.Dimension.SERVICE: report.services,
        engine.Dimension.CLIENT: report.clients,
        engine.Dimension.PROJECT: report.projects,
    }[rule.target]
    return PreviewResponse(
        overhead=OverheadResponse.model_validate(
            report.overhead.model_dump() if report.overhead else {}
        ),
        rows=[ItemRowResponse.model_validate(row.model_dump()) for row in rows],
    )
