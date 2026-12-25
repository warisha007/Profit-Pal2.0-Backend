"""Rule-based reading of plain-language finance notes (English and common Roman Urdu).

"today i delivered 5 orders of xyz amount 123, raw material cost 123 and shipping was 123"
becomes three draft entries. Sentences these rules can't read with confidence are returned as
`unparsed` (and may go to the AI fallback). Nothing here invents a number: every amount comes
from the text, or from quantity x unit price when the text says "each"/"per".
"""

import re
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from app.modules.categories.models import CategoryKind
from app.modules.transactions.models import PaymentStatus


@dataclass(frozen=True, slots=True)
class Named:
    id: uuid.UUID
    name: str


@dataclass(frozen=True, slots=True)
class CategoryRef:
    id: uuid.UUID
    name: str
    kind: CategoryKind


@dataclass(frozen=True, slots=True)
class Context:
    today: date
    categories: list[CategoryRef]
    products: list[Named] = field(default_factory=list)
    services: list[Named] = field(default_factory=list)
    clients: list[Named] = field(default_factory=list)


@dataclass(slots=True)
class Question:
    field: str
    message: str
    options: list[tuple[str, Decimal]]  # (label, amount)


@dataclass(slots=True)
class Draft:
    kind: CategoryKind
    amount: Decimal
    category: CategoryRef
    occurred_on: date
    source_text: str
    description: str
    quantity: Decimal | None = None
    product: Named | None = None
    service: Named | None = None
    client: Named | None = None
    payment_status: PaymentStatus = PaymentStatus.PAID
    question: Question | None = None
    notes: list[str] = field(default_factory=list)
    parsed_by: str = "rules"


@dataclass(slots=True)
class ParseResult:
    drafts: list[Draft]
    unparsed: list[str]


# --- Vocabulary ---------------------------------------------------------------------------

# Checked first: "delivery charges" is a cost even though "delivery" usually means a sale.
_COST_WORDS = (
    r"raw materials?|materials?|inventory|stock|purchased?|bought|buy|kharid\w*|saman|supplier"
    r"|shipping|courier|delivery (?:charges?|cost|fee)|packaging|packing|contractors?"
    r"|freelancers?|subcontract\w*|cogs|marketplace fee|commission"
)
_EXPENSE_WORDS = (
    r"rent|kiraya|salar(?:y|ies)|wages?|tankh?wa?h?|electricity|bijli|utilit(?:y|ies)|internet"
    r"|wifi|phone bill|mobile bill|bills?|marketing|ads?|advert\w*|boost\w*|promotion|fuel"
    r"|petrol|diesel|transport|travel|office|stationery|software|subscriptions?"
    r"|bank (?:charges?|fees?)|expenses?|spent|kharch[ae]?|taxes?"
)
_INCOME_WORDS = (
    r"sold|sell|sales?|delivered|deliver|orders?|received|income|revenue|earned|got paid"
    r"|invoice[ds]?|billed|fees? (?:from|received)|retainer|bech[aei]?|bik[aei]|farokht"
    r"|kamai|aamdani|wusool|mil[ae]"
)
_UNPAID_WORDS = (
    r"unpaid|on credit|credit|udh?aar|pending|due|baa?qi|baki|not paid|will pay|to be paid"
)
_PER_UNIT_WORDS = r"each|per (?:unit|piece|pc|order|item)|per|apiece|har ek|fi"
_QUANTITY_NOUNS = r"orders?|pcs|pieces?|units?|items?|boxes|box|packs?|bottles?|nos|qty|dozens?"

# Words in a note that point to a category (matched against the business's category names).
_CATEGORY_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (r"shipping|courier|delivery (?:charges?|cost|fee)", ("ship", "deliver", "courier")),
    (
        r"raw materials?|materials?|inventory|stock|purchased?|bought|kharid\w*|saman|supplier",
        ("inventor", "material", "purchas", "stock"),
    ),
    (r"packaging|packing", ("packag", "packing")),
    (r"contractors?|freelancers?|subcontract\w*", ("contract", "freelanc")),
    (r"marketplace fee|commission", ("marketplace", "fee", "commission")),
    (r"rent|kiraya", ("rent",)),
    (r"salar(?:y|ies)|wages?|tankh?wa?h?", ("salar", "wage")),
    (r"electricity|bijli|utilit(?:y|ies)|internet|wifi|bills?", ("utilit", "bill", "internet")),
    (r"marketing|ads?|advert\w*|boost\w*|promotion", ("market", "advert")),
    (r"software|subscriptions?", ("software", "subscript")),
    (r"bank (?:charges?|fees?)", ("bank",)),
    (r"fuel|petrol|diesel|transport|travel", ("travel", "fuel", "transport")),
    (r"office|stationery", ("office",)),
    (r"taxes?", ("tax",)),
    (r"retainer", ("retainer",)),
    (r"invoice[ds]?|billed|fees? (?:from|received)|service", ("service",)),
)
_DEFAULT_CATEGORY_HINTS: dict[CategoryKind, tuple[str, ...]] = {
    CategoryKind.INCOME: ("product sales", "sales", "service revenue", "revenue"),
    CategoryKind.COST_OF_SALES: ("inventory", "material", "contract"),
    CategoryKind.EXPENSE: ("other",),
}

_MULTIPLIERS = {
    "k": Decimal(1000),
    "thousand": Decimal(1000),
    "hazar": Decimal(1000),
    "hazaar": Decimal(1000),
    "lakh": Decimal(100000),
    "lac": Decimal(100000),
    "lakhs": Decimal(100000),
    "million": Decimal(1000000),
    "m": Decimal(1000000),
}
_CURRENCY = r"rs\.?|pkr|inr|usd|aed|sar|gbp|eur|rupees?|rupay|dollars?|₨|\$|€|£"
_NUMBER = re.compile(
    rf"(?P<pre>(?:{_CURRENCY})\s*)?(?P<num>\d+(?:\.\d+)?)\s*"
    # The word boundary belongs to the multiplier only, so "800rs" is still read as 800 + rupees.
    rf"(?:(?P<mult>k|thousand|hazaa?r|lakhs?|lac|million|m)\b)?\s*(?P<post>{_CURRENCY})?",
    re.IGNORECASE,
)
_AMOUNT_CUES = re.compile(
    r"(?:amount|for|at|worth|price|total|cost|costs|was|were|is|of|paid|=|:|@)\s*$", re.IGNORECASE
)
_MONTHS = {
    m: i
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"],
        start=1,
    )
}


def _words(pattern: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w-])(?:{pattern})(?![\w-])", re.IGNORECASE)


_COST = _words(_COST_WORDS)
_EXPENSE = _words(_EXPENSE_WORDS)
_INCOME = _words(_INCOME_WORDS)
_UNPAID = _words(_UNPAID_WORDS)
_PER_UNIT = _words(_PER_UNIT_WORDS)
_TOTAL = _words(r"total|in total|altogether|kul")
# "for 2 months": a duration, never an amount.
_DURATION = re.compile(
    r"\s*(?:months?|days?|years?|weeks?|hours?|hrs?|mahin[ae]|din|saal)\b", re.IGNORECASE
)
_QUANTITY = re.compile(rf"\b(\d+)\s*(?:x\s*)?(?:{_QUANTITY_NOUNS})\b", re.IGNORECASE)


# --- Numbers ------------------------------------------------------------------------------


def normalize(text: str) -> str:
    """Removes grouping commas inside numbers (1,250.50 / 1,25,000) and squeezes spaces."""
    text = re.sub(r"(?<=\d),(?=\d{2,3}\b)", "", text)
    # "rs. 500", "i.e. 800": abbreviation dots are not sentence ends.
    text = re.sub(
        r"\b(rs|i\.e|e\.g|etc|approx)\.", lambda m: m[1].replace(".", ""), text, flags=re.IGNORECASE
    )
    return re.sub(r"\s+", " ", text).strip()


@dataclass(frozen=True, slots=True)
class Number:
    value: Decimal
    start: int
    end: int
    has_currency: bool


def numbers_in(text: str) -> list[Number]:
    found: list[Number] = []
    for match in _NUMBER.finditer(text):
        try:
            value = Decimal(match["num"])
        except InvalidOperation:  # pragma: no cover - the regex only matches digits
            continue
        if multiplier := match["mult"]:
            value *= _MULTIPLIERS[multiplier.lower()]
        found.append(
            Number(value, match.start("num"), match.end(), bool(match["pre"] or match["post"]))
        )
    return found


def amounts_mentioned(text: str) -> set[Decimal]:
    """Every number the user wrote (k/lakh expanded): the only amounts a draft may use."""
    return {number.value.normalize() for number in numbers_in(normalize(text))}


# --- Clauses ------------------------------------------------------------------------------


def split_clauses(text: str) -> list[str]:
    parts = re.split(
        r"[;\n]|,(?!\d)|\.(?!\d)|\b(?:and|aur|also|then|plus|&)\b",
        normalize(text),
        flags=re.IGNORECASE,
    )
    # A part without a number is context for the next one ("we boosted the insta post, it cost
    # 800"), so it is joined to it rather than dropped; a trailing one joins the previous part.
    clauses: list[str] = []
    pending = ""
    for part in (p.strip(" .,-") for p in parts if p and p.strip(" .,-")):
        if re.search(r"\d", part):
            clauses.append(f"{pending} {part}".strip())
            pending = ""
        else:
            pending = f"{pending} {part}".strip()
    if pending and clauses:
        clauses[-1] = f"{clauses[-1]} {pending}"
    return clauses


def _date_in(text: str, today: date) -> date | None:
    lower = text.lower()
    if re.search(r"\b(day before yesterday|parson|parsoon)\b", lower):
        return today - timedelta(days=2)
    if re.search(r"\b(yesterday|kal)\b", lower):
        return today - timedelta(days=1)
    if re.search(r"\b(today|aaj|aj)\b", lower):
        return today
    if match := re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", text):
        return _safe_date(int(match[1]), int(match[2]), int(match[3]))
    if match := re.search(
        r"\b(\d{1,2})\s*(?:st|nd|rd|th)?\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b",
        lower,
    ):
        return _safe_date(today.year, _MONTHS[match[2]], int(match[1]), not_after=today)
    if match := re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", text):
        year = int(match[3]) if match[3] else today.year
        return _safe_date(year + 2000 if year < 100 else year, int(match[2]), int(match[1]))
    return None


def _safe_date(year: int, month: int, day: int, not_after: date | None = None) -> date | None:
    try:
        result = date(year, month, day)
    except ValueError:
        return None
    if not_after and result > not_after:  # "28 dec" said in January means last December
        result = result.replace(year=year - 1)
    return result


def _strip_date_numbers(text: str) -> str:
    """Hides numbers that belong to a date, so they aren't read as amounts."""
    text = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", text)
    text = re.sub(r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b", " ", text)
    return re.sub(
        r"\b\d{1,2}\s*(?:st|nd|rd|th)?\s+(?=(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec))",
        " ",
        text,
        flags=re.IGNORECASE,
    )


def _kind(text: str) -> CategoryKind | None:
    if _COST.search(text):
        return CategoryKind.COST_OF_SALES
    if _EXPENSE.search(text):
        return CategoryKind.EXPENSE
    if _INCOME.search(text):
        return CategoryKind.INCOME
    return None


_PLURAL = r"(?:s|es)?(?!\w)"  # "candle" also matches "candles"


def match_name(text: str, items: list[Named]) -> Named | None:
    """The longest item name found in the text (whole name, or all its words of 3+ letters)."""
    lower = text.lower()
    best: Named | None = None
    for item in items:
        name = item.name.lower()
        words = [word for word in re.findall(r"\w+", name) if len(word) >= 3]
        found = re.search(rf"(?<!\w){re.escape(name)}{_PLURAL}", lower) or (
            words and all(re.search(rf"(?<!\w){re.escape(word)}{_PLURAL}", lower) for word in words)
        )
        if found and (best is None or len(item.name) > len(best.name)):
            best = item
    return best


def pick_category(
    text: str, kind: CategoryKind, categories: list[CategoryRef]
) -> tuple[CategoryRef | None, bool]:
    """The category this note points to, and whether it was only a default guess."""
    of_kind = [category for category in categories if category.kind is kind]
    if not of_kind:
        return None, True
    for pattern, hints in _CATEGORY_HINTS:
        if re.search(rf"(?<!\w)(?:{pattern})(?!\w)", text, re.IGNORECASE):
            for category in of_kind:
                if any(hint in category.name.lower() for hint in hints):
                    return category, False
    for hint in _DEFAULT_CATEGORY_HINTS[kind]:
        for category in of_kind:
            if hint in category.name.lower():
                # Sales/revenue is the normal home for income; for costs it really is a guess.
                return category, kind is not CategoryKind.INCOME
    return of_kind[0], True


def _quantity(text: str, product: Named | None) -> tuple[Decimal | None, tuple[int, int] | None]:
    if match := _QUANTITY.search(text):
        return Decimal(match[1]), match.span(1)
    if product is not None:
        name = re.escape(product.name)
        if match := re.search(rf"\b(\d+)\s*(?:x\s*)?(?:of\s+)?{name}", text, re.IGNORECASE):
            return Decimal(match[1]), match.span(1)
        if match := re.search(rf"{name}\s*(?:x|\u00d7)\s*(\d+)\b", text, re.IGNORECASE):
            return Decimal(match[1]), match.span(1)
    return None, None


def _amount(text: str, quantity_span: tuple[int, int] | None) -> Number | None:
    """The amount, only when it is clear: the one number written as money (Rs 500, 500 pkr), else
    the one number cued by a word like 'amount'/'for'/'was', else the only number. Anything
    else is ambiguous and left to the AI or the user."""
    candidates = [
        number
        for number in numbers_in(text)
        if (quantity_span is None or not (number.start <= quantity_span[0] < number.end))
        and not _DURATION.match(text, number.end)
    ]
    with_currency = [number for number in candidates if number.has_currency]
    if with_currency:
        return with_currency[0] if len(with_currency) == 1 else None
    cued = [number for number in candidates if _AMOUNT_CUES.search(text[: number.start])]
    if len(cued) == 1:
        return cued[0]
    return candidates[0] if len(candidates) == 1 else None


def parse_clause(clause: str, context: Context, default_day: date) -> Draft | None:
    kind = _kind(clause)
    if kind is None:
        return None
    product = match_name(clause, context.products)
    service = match_name(clause, context.services)
    client = match_name(clause, context.clients)
    day = _date_in(clause, context.today) or default_day
    readable = _strip_date_numbers(clause)
    quantity, quantity_span = _quantity(readable, product)
    number = _amount(readable, quantity_span)
    if number is None:
        return None
    category, guessed = pick_category(clause, kind, context.categories)
    if category is None:
        return None

    draft = Draft(
        kind=kind,
        amount=number.value,
        category=category,
        occurred_on=day,
        source_text=clause,
        description=clause[:1].upper() + clause[1:500],
        quantity=quantity,
        product=product,
        service=service,
        client=client,
        payment_status=PaymentStatus.UNPAID if _UNPAID.search(clause) else PaymentStatus.PAID,
    )
    if guessed:
        draft.notes.append(f'Category guessed as "{category.name}". Change it if needed.')
    if quantity is not None and quantity > 1:
        per_unit = _PER_UNIT.search(readable[max(0, number.start - 12) : number.end + 20])
        if per_unit and not _TOTAL.search(readable):
            draft.amount = number.value * quantity
            draft.notes.append(
                f"{_plain(quantity)} x {_plain(number.value)} each = {_plain(draft.amount)}."
            )
        elif not _TOTAL.search(readable):
            draft.question = Question(
                field="amount",
                message=f"Is {_plain(number.value)} the total, or the price of each one?",
                options=[
                    ("Total", number.value),
                    (f"Each (x{_plain(quantity)})", number.value * quantity),
                ],
            )
    return draft


def _plain(value: Decimal) -> str:
    return f"{value.normalize():f}"


def parse(text: str, context: Context) -> ParseResult:
    """Splits the note into clauses and reads each one. A date said once ("yesterday i sold...,
    shipping 200") applies to the following clauses too."""
    drafts: list[Draft] = []
    unparsed: list[str] = []
    default_day = context.today
    for clause in split_clauses(text):
        default_day = _date_in(clause, context.today) or default_day
        draft = parse_clause(clause, context, default_day)
        if draft is None:
            unparsed.append(clause)
        else:
            drafts.append(draft)
    if not drafts and not unparsed and text.strip():
        unparsed.append(normalize(text)[:500])  # nothing with an amount in it
    return ParseResult(drafts, unparsed)
