# ruff: noqa: E501
"""Alerts centre: alerts with their evidence, dismiss, feedback, and the rule thresholds."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Query, status
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.api.dependencies import (
    Access,
    CurrentBusiness,
    CurrentUser,
    DbSession,
    ManagedBusiness,
    require_feature,
)
from app.core.exceptions import NotFoundError, UnprocessableError
from app.modules.alerts import service
from app.modules.alerts.models import Alert, AlertFeedback, AlertRule, AlertStatus
from app.modules.alerts.rules import RULES
from app.modules.audit import service as audit
from app.shared.lists import get_item
from app.shared.schemas import ApiSchema, RequestSchema

router = APIRouter(prefix="/alerts", tags=["alerts"], dependencies=[require_feature("alerts")])


class Evidence(ApiSchema):
    label: str
    value: str
    filters: dict[str, str]  # transaction filters that list these records


class AlertResponse(ApiSchema):
    id: uuid.UUID
    rule_key: str
    status: AlertStatus
    severity: str
    title: str
    metric: str
    comparison: str
    compared_from: date
    compared_to: date
    evidence: list[Evidence]
    next_step: str
    next_step_link: str
    created_at: datetime
    last_seen_at: datetime
    useful: bool | None  # your answer to "was this useful?"


class AlertsResponse(ApiSchema):
    items: list[AlertResponse]
    held_back: list[str]  # rules that couldn't run on this data, and why
    useful: int
    answered: int


class RuleResponse(ApiSchema):
    key: str
    title: str
    description: str
    unit: str
    enabled: bool
    threshold: Decimal
    default: Decimal
    minimum: Decimal
    maximum: Decimal


class RuleUpdate(RequestSchema):
    enabled: bool
    threshold: Decimal = Field(ge=0, le=100_000, decimal_places=3)


class FeedbackRequest(RequestSchema):
    useful: bool


def _responses(session: DbSession, user_id: uuid.UUID, alerts: list[Alert]) -> list[AlertResponse]:
    answers = dict(
        session.execute(
            select(AlertFeedback.alert_id, AlertFeedback.useful).where(
                AlertFeedback.user_id == user_id, AlertFeedback.alert_id.in_([a.id for a in alerts])
            )
        )
        .tuples()
        .all()
    )
    return [
        AlertResponse.model_validate(
            {
                **{c.key: getattr(a, c.key) for c in Alert.__table__.columns},
                "created_at": a.created_at,
                "useful": answers.get(a.id),
            }
        )
        for a in alerts
    ]


@router.get(
    "", response_model=AlertsResponse, summary="Alerts (re-evaluated when older than 15 minutes)"
)
def list_alerts(
    access: Access,
    business: CurrentBusiness,
    user: CurrentUser,
    session: DbSession,
    status_filter: Annotated[AlertStatus | None, Query(alias="status")] = None,
    refresh: bool = False,
) -> AlertsResponse:
    refresh = refresh and access.support_session_id is None  # read-only for staff
    held_back = service.run(session, business) if refresh else []
    if not refresh and access.support_session_id is None:
        service.run_if_stale(session, business)
    wanted = [status_filter] if status_filter else [AlertStatus.ACTIVE]
    alerts = list(
        session.scalars(
            select(Alert)
            .where(Alert.business_id == business.id, Alert.status.in_(wanted))
            .order_by(Alert.severity, Alert.last_seen_at.desc())
            .limit(200)
        )
    )
    useful, answered = service.trust(session, business)
    return AlertsResponse(
        items=_responses(session, user.id, alerts),
        held_back=held_back,
        useful=useful,
        answered=answered,
    )


@router.post("/{alert_id}/dismiss", response_model=AlertResponse, summary="Dismiss an alert")
def dismiss(
    alert_id: uuid.UUID, business: CurrentBusiness, user: CurrentUser, session: DbSession
) -> AlertResponse:
    alert = get_item(session, Alert, business.id, alert_id, "alert")
    alert.status, alert.dismissed_at, alert.dismissed_by = (
        AlertStatus.DISMISSED,
        datetime.now(UTC),
        user.id,
    )
    audit.record(
        session,
        business_id=business.id,
        entity_type="alert",
        entity_id=alert.id,
        action="dismissed",
        actor_id=user.id,
        after={"rule": alert.rule_key},
    )
    session.commit()
    return _responses(session, user.id, [alert])[0]


@router.post(
    "/{alert_id}/feedback", status_code=status.HTTP_204_NO_CONTENT, summary="Was this alert useful?"
)
def feedback(
    alert_id: uuid.UUID,
    body: FeedbackRequest,
    business: CurrentBusiness,
    user: CurrentUser,
    session: DbSession,
) -> None:
    get_item(session, Alert, business.id, alert_id, "alert")
    session.execute(
        insert(AlertFeedback)
        .values(
            id=uuid.uuid4(),
            business_id=business.id,
            alert_id=alert_id,
            user_id=user.id,
            useful=body.useful,
        )
        .on_conflict_do_update(
            constraint="uq_alert_feedback_alert_user", set_={"useful": body.useful}
        )
    )
    session.commit()


@router.get("/rules", response_model=list[RuleResponse], summary="Alert rules and their thresholds")
def list_rules(business: CurrentBusiness, session: DbSession) -> list[RuleResponse]:
    current = service.settings(session, business)
    return [
        RuleResponse(
            key=k,
            title=s.title,
            description=s.description,
            unit=s.unit,
            enabled=current[k][0],
            threshold=current[k][1],
            default=s.default,
            minimum=s.minimum,
            maximum=s.maximum,
        )
        for k, s in RULES.items()
    ]


@router.put(
    "/rules/{key}", response_model=RuleResponse, summary="Change a rule's threshold or turn it off"
)
def update_rule(
    key: str, body: RuleUpdate, business: ManagedBusiness, user: CurrentUser, session: DbSession
) -> RuleResponse:
    spec = RULES.get(key)
    if spec is None:
        raise NotFoundError("There is no alert rule with this key.")
    if not spec.minimum <= body.threshold <= spec.maximum:
        message = f"Choose a value from {spec.minimum.normalize():f} to {spec.maximum.normalize():f} {spec.unit}."
        raise UnprocessableError(
            message, details=[{"field": "threshold", "message": message, "type": "invalid"}]
        )
    before: dict[str, Any] = {
        "enabled": service.settings(session, business)[key][0],
        "threshold": str(service.settings(session, business)[key][1]),
    }
    rule = session.scalar(
        select(AlertRule).where(AlertRule.business_id == business.id, AlertRule.rule_key == key)
    )
    if rule is None:
        rule = AlertRule(
            business_id=business.id,
            rule_key=key,
            updated_by=user.id,
            enabled=body.enabled,
            threshold=body.threshold,
        )
        session.add(rule)
    rule.enabled, rule.threshold, rule.updated_by = body.enabled, body.threshold, user.id
    session.flush()
    audit.record(
        session,
        business_id=business.id,
        entity_type="alert_rule",
        entity_id=rule.id,
        action="updated",
        actor_id=user.id,
        before=before,
        after={"enabled": body.enabled, "threshold": str(body.threshold)},
    )
    session.commit()
    service.run(session, business)  # thresholds take effect at once
    return RuleResponse(
        key=key,
        title=spec.title,
        description=spec.description,
        unit=spec.unit,
        enabled=body.enabled,
        threshold=body.threshold,
        default=spec.default,
        minimum=spec.minimum,
        maximum=spec.maximum,
    )
