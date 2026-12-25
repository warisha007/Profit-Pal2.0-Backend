"""Quick entry: plain-language note -> draft transactions (never saved here).

Rules first (free, instant, nothing leaves the server). Only the parts the rules can't read go to
the AI chain, within a daily limit per business. Every AI proposal is checked: its amounts must
appear in the user's own words, and categories, products and clients must be the business's own.
"""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.billing import entitlements
from app.modules.businesses.models import Business
from app.modules.businesses.service import require_profile
from app.modules.catalog.models import Client, Product, Service
from app.modules.categories.models import Category, CategoryKind
from app.modules.platform.service import setting
from app.modules.quick_entry import parser
from app.modules.quick_entry.ai import AiUnavailableError, Extractor
from app.modules.quick_entry.models import QuickEntryLog
from app.modules.quick_entry.schemas import (
    AmountOption,
    DraftEntry,
    DraftQuestion,
    ParseResponse,
)
from app.modules.transactions.models import PaymentStatus
from app.modules.transactions.service import business_today
from app.modules.users.models import User
from app.shared.money import fits_currency, format_amount

AI_SYSTEM_PROMPT = """You turn a small business owner's notes into transactions.
Reply with JSON only, in this shape:
{"entries":[{"kind":"income|cost_of_sales|expense","amount":"123.50","quantity":null,
"category":"<a category name from the list>","product":null,"client":null,
"date":"YYYY-MM-DD","unpaid":false,"text":"<the words this entry came from>"}]}
Rules:
- Use only numbers written in the notes. Never guess an amount. If the notes give a quantity and a
  price "each"/"per", the amount is quantity x price and "quantity" is set.
- kind: income = money earned from sales or clients; cost_of_sales = costs of what was sold
  (materials, stock, shipping, packaging, contractors); expense = running costs (rent, salaries,
  bills, marketing).
- Pick "category", "product" and "client" only from the lists given; otherwise null.
- Leave out anything that is not money in or out of the business, and personal spending.
- Notes may be in English, Roman Urdu or Urdu."""


def _context(session: Session, business: Business) -> parser.Context:
    def active(model: type[Product | Service | Client]) -> list[parser.Named]:
        rows = session.execute(
            select(model.id, model.name).where(
                model.business_id == business.id, model.archived_at.is_(None)
            )
        )
        return [parser.Named(item_id, name) for item_id, name in rows]

    categories = session.execute(
        select(Category.id, Category.name, Category.kind)
        .where(Category.business_id == business.id, Category.archived_at.is_(None))
        .order_by(Category.name_key)
    )
    return parser.Context(
        today=business_today(business),
        categories=[parser.CategoryRef(item_id, name, kind) for item_id, name, kind in categories],
        products=active(Product),
        services=active(Service),
        clients=active(Client),
    )


def _ai_uses_today(session: Session, business: Business) -> int:
    since = datetime.now(UTC) - timedelta(days=1)
    count = session.scalar(
        select(func.count()).where(
            QuickEntryLog.business_id == business.id,
            QuickEntryLog.used_ai.is_(True),
            QuickEntryLog.created_at >= since,
        )
    )
    return count or 0


def _ai_user_message(text: str, context: parser.Context, currency: str) -> str:
    def names(items: list[parser.Named]) -> str:
        return ", ".join(item.name for item in items[:200]) or "(none)"

    by_kind = {
        kind: ", ".join(c.name for c in context.categories if c.kind is kind)
        for kind in CategoryKind
    }
    return (
        f"Today is {context.today.isoformat()}. Currency: {currency}.\n"
        f"Categories - income: {by_kind[CategoryKind.INCOME]}; "
        f"cost_of_sales: {by_kind[CategoryKind.COST_OF_SALES]}; "
        f"expense: {by_kind[CategoryKind.EXPENSE]}.\n"
        f"Products: {names(context.products)}\nServices: {names(context.services)}\n"
        f"Clients: {names(context.clients)}\nNotes:\n{text}"
    )


def _decimal(value: object) -> Decimal | None:
    """A model's number as an exact decimal (a JSON float is read from its shortest text form)."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    text = repr(value) if isinstance(value, float) else str(value)
    try:
        number = Decimal(text.replace(",", "").strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _verified_ai_draft(
    raw: dict[str, Any], context: parser.Context, mentioned: set[Decimal]
) -> parser.Draft | None:
    """An AI proposal that passes every check, or None."""
    try:
        kind = CategoryKind(str(raw.get("kind")))
    except ValueError:
        return None
    amount, quantity = _decimal(raw.get("amount")), _decimal(raw.get("quantity"))
    if amount is None or amount <= 0:
        return None
    notes: list[str] = []
    if quantity is not None and (quantity <= 0 or quantity.normalize() not in mentioned):
        quantity = None
    if amount.normalize() not in mentioned:
        # Allowed only as quantity x a price that was written down.
        if quantity is None or (unit := (amount / quantity).normalize()) not in mentioned:
            return None
        notes.append(f"{quantity.normalize():f} x {unit:f} each = {amount.normalize():f}.")

    source = str(raw.get("text") or "").strip()[:500]
    category_name = str(raw.get("category") or "").strip().lower()
    category = next(
        (c for c in context.categories if c.kind is kind and c.name.lower() == category_name), None
    )
    if category is None:
        category, _ = parser.pick_category(source, kind, context.categories)
        if category is None:
            return None
        notes.append(f'Category guessed as "{category.name}". Change it if needed.')

    day = context.today
    try:
        proposed = date.fromisoformat(str(raw.get("date")))
        if abs((proposed - context.today).days) <= 366:
            day = proposed
    except ValueError:
        pass

    def named(field: str, items: list[parser.Named]) -> parser.Named | None:
        name = str(raw.get(field) or "").strip()
        return parser.match_name(name, items) if name else None

    return parser.Draft(
        kind=kind,
        amount=amount,
        category=category,
        occurred_on=day,
        source_text=source,
        description=(source[:1].upper() + source[1:]) or category.name,
        quantity=quantity,
        product=named("product", context.products),
        client=named("client", context.clients),
        payment_status=PaymentStatus.UNPAID if raw.get("unpaid") is True else PaymentStatus.PAID,
        notes=notes,
        parsed_by="ai",
    )


def _entry(draft: parser.Draft, currency: str) -> DraftEntry:
    def money(value: Decimal) -> str:
        # Never rounded: an amount with too many decimals is shown as written and refused on save.
        return (
            format_amount(value, currency)
            if fits_currency(value, currency)
            else f"{value.normalize():f}"
        )

    question = None
    if draft.question:
        question = DraftQuestion(
            field=draft.question.field,
            message=draft.question.message,
            options=[
                AmountOption(label=label, amount=money(value))
                for label, value in draft.question.options
            ],
        )
    return DraftEntry(
        kind=draft.kind,
        amount=money(draft.amount),
        quantity=None if draft.quantity is None else f"{draft.quantity.normalize():f}",
        category_id=draft.category.id,
        category_name=draft.category.name,
        product_id=draft.product.id if draft.product else None,
        product_name=draft.product.name if draft.product else None,
        service_id=draft.service.id if draft.service else None,
        client_id=draft.client.id if draft.client else None,
        occurred_on=draft.occurred_on,
        description=draft.description,
        counterparty=draft.client.name if draft.client else None,
        payment_status=draft.payment_status,
        source_text=draft.source_text,
        parsed_by=draft.parsed_by,
        question=question,
        notes=draft.notes,
    )


def parse_note(
    session: Session,
    business: Business,
    user: User,
    text: str,
    extractor: Extractor,
    *,
    daily_ai_limit: int,
) -> ParseResponse:
    context = _context(session, business)
    currency = require_profile(business).base_currency
    result = parser.parse(text, context)
    drafts, unparsed, notes = list(result.drafts), list(result.unparsed), []
    provider: str | None = None

    ent = entitlements.resolve(session, business.id)
    if (
        unparsed
        and extractor.available
        and setting(session, "ai_quick_entry_enabled")
        and (ent.allows("ai_quick_entry"))
    ):
        credits_message = entitlements.limit_reached(session, business, "ai_credits")
        if credits_message:
            notes.append(credits_message + " Add the remaining parts by hand.")
        elif _ai_uses_today(session, business) >= daily_ai_limit:
            notes.append("Today's AI limit is reached; add the remaining parts by hand.")
        else:
            # The AI sees the whole note for context, and is told what the rules already read.
            already = "; ".join(f"{d.kind.value} {d.amount.normalize():f}" for d in drafts)
            message = _ai_user_message(text, context, currency)
            if already:
                message += f"\nAlready recorded (do not repeat): {already}"
            mentioned = parser.amounts_mentioned(text)
            taken = {(d.kind, d.amount.normalize()) for d in drafts}

            def verify(reply: dict[str, Any]) -> list[parser.Draft]:
                raw_entries = reply.get("entries")
                return [
                    draft
                    for raw in (raw_entries if isinstance(raw_entries, list) else [])[:20]
                    if isinstance(raw, dict)
                    and (draft := _verified_ai_draft(raw, context, mentioned)) is not None
                    # Skip anything the rules already turned into an entry.
                    and (draft.kind, draft.amount.normalize()) not in taken
                ]

            try:
                # A reply with nothing usable lets the next model try.
                provider, reply = extractor.extract(
                    AI_SYSTEM_PROMPT, message, lambda reply: bool(verify(reply))
                )
            except AiUnavailableError:
                notes.append(
                    "The AI helper couldn't read it right now; add the remaining parts by hand."
                )
            else:
                verified = verify(reply)
                drafts += verified
                # A hard part stays listed unless one of its numbers became an entry.
                used = {d.amount.normalize() for d in verified} | {
                    d.quantity.normalize() for d in verified if d.quantity is not None
                }
                used |= {(d.amount / d.quantity).normalize() for d in verified if d.quantity}
                unparsed = [part for part in unparsed if not parser.amounts_mentioned(part) & used]
                if unparsed:
                    notes.append("Some parts couldn't be read; add them by hand.")

    response = ParseResponse(
        entries=[_entry(draft, currency) for draft in drafts],
        unparsed=unparsed,
        used_ai=provider is not None,
        ai_available=extractor.available,
        notes=notes,
    )
    session.add(
        QuickEntryLog(
            business_id=business.id,
            user_id=user.id,
            text=text,
            used_ai=provider is not None,
            provider=provider,
            result=json.loads(response.model_dump_json(by_alias=True)),
        )
    )
    session.commit()
    return response
