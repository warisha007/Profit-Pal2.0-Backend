"""AI assistant: questions grounded in calculated numbers, the period briefing, feedback."""

import uuid
from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.api.dependencies import CurrentBusiness, CurrentUser, DbSession
from app.modules.assistant import service
from app.modules.assistant.models import AiFeedback, AiInsight
from app.modules.assistant.tools import Period
from app.modules.metrics.router import report_period
from app.modules.quick_entry.ai import Extractor
from app.modules.quick_entry.router import get_extractor
from app.shared.lists import get_item
from app.shared.schemas import ApiSchema, RequestSchema
from app.shared.text import PrintableText

router = APIRouter(prefix="/assistant", tags=["assistant"])


class AskRequest(RequestSchema):
    question: Annotated[PrintableText, Field(min_length=2, max_length=500)]


class FeedbackRequest(RequestSchema):
    correct: bool


class InsightResponse(ApiSchema):
    id: uuid.UUID
    kind: str
    question: str | None
    intent: str
    period_from: date
    period_to: date
    answer: str
    facts: list[dict[str, Any]]  # each with label, shown value, period and record filters
    limitations: list[str]
    source: str  # "ai" (phrased by a model, numbers checked) or "template"
    prompt_version: str
    disclaimer: str
    created_at: datetime
    correct: bool | None


def _response(session: DbSession, user_id: uuid.UUID, insight: AiInsight) -> InsightResponse:
    answer = session.scalar(
        select(AiFeedback.correct).where(
            AiFeedback.insight_id == insight.id, AiFeedback.user_id == user_id
        )
    )
    return InsightResponse(
        id=insight.id,
        kind=insight.kind,
        question=insight.question,
        intent=insight.intent,
        period_from=insight.period_from,
        period_to=insight.period_to,
        answer=insight.answer,
        facts=insight.facts,
        limitations=insight.limitations,
        source=insight.source,
        prompt_version=insight.prompt_version,
        disclaimer=service.DISCLAIMER,
        created_at=insight.created_at,
        correct=answer,
    )


@router.post("/ask", response_model=InsightResponse, summary="Ask about your numbers")
def ask(
    body: AskRequest,
    business: CurrentBusiness,
    user: CurrentUser,
    session: DbSession,
    extractor: Annotated[Extractor, Depends(get_extractor)],
) -> InsightResponse:
    insight = service.ask(session, business, user, extractor, body.question)
    session.refresh(insight)
    return _response(session, user.id, insight)


@router.get(
    "/briefing",
    response_model=InsightResponse,
    summary="Plain-language summary of a period (no AI)",
)
def briefing(
    business: CurrentBusiness,
    user: CurrentUser,
    session: DbSession,
    date_from: Annotated[date | None, Query(alias="dateFrom")] = None,
    date_to: Annotated[date | None, Query(alias="dateTo")] = None,
) -> InsightResponse:
    start, end = report_period(business, date_from, date_to)
    label = f"{start:%d %b %Y} to {end:%d %b %Y}"
    insight = service.briefing(session, business, user, Period(start, end, label))
    session.refresh(insight)
    return _response(session, user.id, insight)


@router.get("/history", response_model=list[InsightResponse], summary="Your recent questions")
def history(
    business: CurrentBusiness, user: CurrentUser, session: DbSession
) -> list[InsightResponse]:
    items = session.scalars(
        select(AiInsight)
        .where(
            AiInsight.business_id == business.id,
            AiInsight.kind == "answer",
            AiInsight.created_by == user.id,
        )
        .order_by(AiInsight.created_at.desc())
        .limit(20)
    )
    return [_response(session, user.id, i) for i in items]


@router.post(
    "/insights/{insight_id}/feedback",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Was this correct?",
)
def feedback(
    insight_id: uuid.UUID,
    body: FeedbackRequest,
    business: CurrentBusiness,
    user: CurrentUser,
    session: DbSession,
) -> None:
    get_item(session, AiInsight, business.id, insight_id, "answer")
    session.execute(
        insert(AiFeedback)
        .values(
            id=uuid.uuid4(),
            business_id=business.id,
            insight_id=insight_id,
            user_id=user.id,
            correct=body.correct,
        )
        .on_conflict_do_update(
            constraint="uq_ai_feedback_insight_user", set_={"correct": body.correct}
        )
    )
    session.commit()
