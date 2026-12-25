# ruff: noqa: E501
"""The assistant's orchestrator. Code, not the model, decides which approved tool answers a
question and for which period; the model only rephrases the tool's facts. Every number in a
model's answer must be one of those facts, otherwise the template answer is used instead."""

import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError
from app.modules.assistant.models import AiInsight, UsageRecord
from app.modules.assistant.tools import Intent, Period, ToolResult, Tools, parse_period
from app.modules.billing import entitlements
from app.modules.businesses.models import Business
from app.modules.businesses.service import require_profile
from app.modules.platform.service import setting
from app.modules.quick_entry.ai import AiUnavailableError, Extractor
from app.modules.transactions import recurring
from app.modules.transactions.service import business_today, has_transactions
from app.modules.users.models import User

# Bump when a prompt changes; stored with every answer, and the eval suite runs against it.
PROMPT_VERSION = "assistant-2026-12-03.1"
DISCLAIMER = "This is information from your own records, not financial, tax or legal advice."

KEYWORDS: list[tuple[Intent, tuple[str, ...]]] = [
    (
        Intent.OVERDUE,
        (
            "overdue",
            "owe me",
            "owes",
            "owed",
            "receivable",
            "unpaid",
            "late pay",
            "who hasn't paid",
        ),
    ),
    (
        Intent.COMPARE,
        (
            "compare",
            "compared",
            " vs",
            "versus",
            "than last",
            "change",
            "growth",
            "grow",
            "better",
            "worse",
        ),
    ),
    (
        Intent.TOP_ITEMS,
        (
            "best",
            "worst",
            "most profitable",
            "least profitable",
            "top ",
            "which product",
            "which project",
            "by product",
            "by project",
        ),
    ),
    (Intent.CASH, ("cash", "bank balance", "money in", "money out")),
    (
        Intent.PNL,
        (
            "profit",
            "revenue",
            "sales",
            "earn",
            "made",
            "income",
            "expense",
            "spend",
            "spent",
            "cost",
            "margin",
            "loss",
            "how am i doing",
            "how did i do",
        ),
    ),
]

PHRASE_SYSTEM = """You turn verified business figures into a short, plain answer for a small-business owner.
Rules: use ONLY the facts given; copy every number exactly as shown in "shown"; do not calculate, round, add or estimate anything; do not give financial, tax or legal advice; 2 to 4 sentences; no markdown.
Reply with JSON only: {"answer": "..."}"""

CLASSIFY_SYSTEM = """Classify a small-business owner's question about their own finances.
Reply with JSON only: {"intent": one of "pnl","compare","overdue","cash","top_items","help"}.
pnl = revenue/costs/profit; compare = change vs an earlier period; overdue = money customers owe; cash = cash in/out/balance; top_items = best or worst products/projects; help = anything else."""


class Phrased(BaseModel):
    answer: str = Field(min_length=1, max_length=1200)


class Classified(BaseModel):
    intent: Intent


def classify(question: str) -> Intent | None:
    text = f" {question.lower()} "
    for intent, words in KEYWORDS:
        if any(word in text for word in words):
            return intent
    return None


_NUMBER = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def numbers_in(text: str) -> set[Decimal]:
    out = set()
    for raw in _NUMBER.findall(text):
        try:
            out.add(Decimal(raw.replace(",", "")))
        except InvalidOperation:
            continue
    return out


def grounded(answer: str, allowed_text: str, result: ToolResult) -> bool:
    """Every number in the answer is a fact value, or appears in the template wording (dates,
    counts). The automated check behind 'every figure exists in the engine output'."""
    allowed = numbers_in(allowed_text) | {f.value for f in result.facts if f.value is not None}
    allowed |= {abs(f.value) for f in result.facts if f.value is not None}
    return numbers_in(answer) <= allowed


def _cap(session: Session, business: Business) -> None:
    since = datetime.now(UTC) - timedelta(days=1)
    used = session.scalar(
        select(func.count()).where(
            UsageRecord.business_id == business.id, UsageRecord.created_at >= since
        )
    )
    limit = int(setting(session, "assistant_daily_limit"))
    if (used or 0) >= limit:
        raise ConflictError(
            f"You've asked {limit} questions today, the daily limit. Try again tomorrow.",
            code="ai_limit",
        )


def run_tool(tools: Tools, intent: Intent, period: Period) -> ToolResult:
    if intent is Intent.COMPARE:
        return tools.compare(period)
    if intent is Intent.OVERDUE:
        return tools.overdue()
    if intent is Intent.CASH:
        return tools.cash(period)
    if intent is Intent.TOP_ITEMS:
        return tools.top_items(period)
    return tools.pnl(period)


HELP = (
    "I can answer questions about your own numbers: profit, revenue and costs for a period, "
    "how a period compares with the one before, overdue invoices, cash, and your best or worst "
    "products or projects. For example: “How much profit did I make last month?”"
)


def ask(
    session: Session, business: Business, user: User, extractor: Extractor, question: str
) -> AiInsight:
    if not setting(session, "ai_assistant_enabled"):
        raise ConflictError("The assistant is switched off for now.", code="ai_disabled")
    entitlements.require_feature(session, business.id, "ai_assistant")
    entitlements.check_limit(session, business, "ai_credits")
    _cap(session, business)
    recurring.catch_up(session, business)
    today = business_today(business)
    profile = require_profile(business)
    period = parse_period(question, today, profile.fiscal_year_start_month)
    intent = classify(question)
    model: str | None = None
    if intent is None and extractor.available:
        try:
            model, reply = extractor.extract(CLASSIFY_SYSTEM, question[:500])
            intent = Classified.model_validate(reply).intent
        except AiUnavailableError, ValidationError:
            intent = None
    intent = intent or Intent.HELP

    if intent is Intent.HELP:
        return _save(
            session, business, user, question, intent, period, HELP, None, [], [], "template", model
        )
    if not has_transactions(session, business):  # data gate: nothing to answer from
        text = "You haven't recorded any transactions yet, so I can't answer that. Add or import some first."
        return _save(
            session, business, user, question, intent, period, text, None, [], [], "template", model
        )

    result = run_tool(Tools(session, business, today), intent, period)
    template = " ".join(result.sentences)
    answer, source = template, "template"
    if extractor.available and result.facts:
        facts = [f.as_dict(profile.base_currency) for f in result.facts]
        payload = json.dumps(
            {
                "question": question[:500],
                "period": result.period.label,
                "facts": [
                    {"label": f["label"], "shown": f["shown"], "period": f["period"]} for f in facts
                ],
            }
        )
        try:
            model, reply = extractor.extract(PHRASE_SYSTEM, payload, accept=lambda r: "answer" in r)
            phrased = Phrased.model_validate(reply).answer.strip()
            if grounded(phrased, template, result):
                answer, source = phrased, "ai"
        except AiUnavailableError, ValidationError:
            pass
    return _save(
        session,
        business,
        user,
        question,
        intent,
        result.period,
        answer,
        result,
        result.limitations,
        [f.as_dict(profile.base_currency) for f in result.facts],
        source,
        model,
    )


def briefing(session: Session, business: Business, user: User, period: Period) -> AiInsight:
    """Release A bridge: a period summary from engine output only, no language model."""
    recurring.catch_up(session, business)
    tools = Tools(session, business, business_today(business))
    pnl, cash, overdue = tools.pnl(period), tools.cash(period), tools.overdue()
    sentences = [*pnl.sentences, cash.sentences[0], overdue.sentences[0]]
    facts = [f.as_dict(tools.currency) for f in (*pnl.facts, *cash.facts[:3], *overdue.facts[:1])]
    insight = AiInsight(
        business_id=business.id,
        kind="briefing",
        question=None,
        intent="briefing",
        period_from=period.start,
        period_to=period.end,
        answer=" ".join(sentences),
        facts=facts,
        limitations=pnl.limitations,
        source="template",
        model=None,
        prompt_version="briefing-template.1",
        created_by=user.id,
    )
    session.add(insight)
    session.commit()
    return insight


def _save(
    session: Session,
    business: Business,
    user: User,
    question: str,
    intent: Intent,
    period: Period,
    answer: str,
    result: ToolResult | None,
    limitations: list[str],
    facts: list[dict[str, object]],
    source: str,
    model: str | None,
) -> AiInsight:
    del result
    insight = AiInsight(
        business_id=business.id,
        kind="answer",
        question=question,
        intent=intent.value,
        period_from=period.start,
        period_to=period.end,
        answer=answer,
        facts=facts,
        limitations=limitations,
        source=source,
        model=model,
        prompt_version=PROMPT_VERSION,
        created_by=user.id,
    )
    session.add(insight)
    session.add(UsageRecord(business_id=business.id, user_id=user.id, kind="ask", model=model))
    session.commit()
    return insight
