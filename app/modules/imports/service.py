"""Staged imports: upload -> map -> validate -> confirm (atomic) -> revert (one batch).

Large files are validated and confirmed in a background thread with its own database session;
progress is saved on the batch so the page can poll it. A confirm runs in one database
transaction, so it either creates every accepted transaction or none.
"""

import csv
import io
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, insert, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.modules.audit.models import AuditEvent
from app.modules.audit.service import json_value, record
from app.modules.businesses.models import Business
from app.modules.businesses.service import require_profile
from app.modules.categories.models import Category
from app.modules.exports.csv_safe import safe_cell
from app.modules.imports import mapping as maps
from app.modules.imports.models import BatchStatus, ImportBatch, ImportRow, RowStatus
from app.modules.imports.parsing import Table
from app.modules.transactions.models import (
    PaymentStatus,
    Transaction,
    TransactionSource,
    TransactionStatus,
)
from app.modules.transactions.service import (
    AUDITED_FIELDS,
    EARLIEST_DATE,
    MAX_DAYS_AHEAD,
    business_today,
)
from app.modules.users.models import User
from app.shared.lists import get_item
from app.shared.money import format_amount

logger = logging.getLogger(__name__)

ENTITY = "import"
BACKGROUND_THRESHOLD = 500  # rows; larger files are processed in the background
MAX_UPLOADS_PER_DAY = 30
_CHUNK = 500


def _batch_or_404(session: Session, business: Business, batch_id: uuid.UUID) -> ImportBatch:
    return get_item(session, ImportBatch, business.id, batch_id, "import")


def create_batch(
    session: Session, business: Business, user: User, file_name: str, table: Table
) -> ImportBatch:
    # Each upload stores up to 10,000 staged rows, so uploads per day are capped.
    since = datetime.now(UTC) - timedelta(days=1)
    recent = session.scalar(
        select(func.count()).where(
            ImportBatch.business_id == business.id, ImportBatch.created_at >= since
        )
    )
    if (recent or 0) >= MAX_UPLOADS_PER_DAY:
        raise ConflictError(
            f"You can upload at most {MAX_UPLOADS_PER_DAY} files a day. Try again tomorrow.",
            code="upload_limit",
        )
    batch = ImportBatch(
        id=uuid.uuid4(),
        business_id=business.id,
        file_name=maps.clean_text(file_name, 255) or "import",
        status=BatchStatus.UPLOADED,
        headers=table.headers,
        total_rows=len(table.rows),
        created_by=user.id,
    )
    session.add(batch)
    session.flush()
    session.execute(
        insert(ImportRow),
        [
            {
                "id": uuid.uuid4(),
                "business_id": business.id,
                "batch_id": batch.id,
                "line": line,
                "raw": cells,
                "status": RowStatus.PENDING,
            }
            for line, cells in table.rows
        ],
    )
    record(
        session,
        business_id=business.id,
        entity_type=ENTITY,
        entity_id=batch.id,
        action="uploaded",
        actor_id=user.id,
        after={"file": batch.file_name, "rows": batch.total_rows},
    )
    session.commit()
    return batch


def set_mapping(
    session: Session, business: Business, batch: ImportBatch, mapping: maps.Mapping
) -> None:
    if batch.status not in {BatchStatus.UPLOADED, BatchStatus.READY}:
        raise ConflictError("This import can no longer be changed.", code="import_locked")
    missing = mapping.columns() - set(batch.headers)
    if missing:
        message = f"These columns aren't in the file: {', '.join(sorted(missing))}"
        raise UnprocessableError(
            message, details=[{"field": "mapping", "message": message, "type": "invalid"}]
        )
    required = {
        "debit_credit": ("debit_column", "credit_column"),
        "type_column": ("amount_column", "type_column"),
    }
    for field in required.get(mapping.amount_mode, ("amount_column",)):
        if getattr(mapping, field) is None:
            message = "Choose the amount column(s) for this layout."
            raise UnprocessableError(
                message, details=[{"field": field, "message": message, "type": "missing"}]
            )
    batch.mapping = mapping.model_dump(mode="json")
    batch.status = BatchStatus.VALIDATING
    batch.processed_rows = 0
    session.commit()


def validate(session: Session, batch_id: uuid.UUID, progress: Callable[[int], None]) -> None:
    """Checks every row, flags duplicates (against saved transactions and earlier rows)."""
    batch = session.get_one(ImportBatch, batch_id)
    business = session.get_one(Business, batch.business_id)
    mapping = maps.Mapping.model_validate(batch.mapping)
    currency = require_profile(business).base_currency
    today = business_today(business)
    categories = [
        maps.CategoryInfo(c.id, c.name, c.kind, c.archived_at is None)
        for c in session.scalars(select(Category).where(Category.business_id == business.id))
    ]
    rows = list(
        session.scalars(
            select(ImportRow).where(ImportRow.batch_id == batch.id).order_by(ImportRow.line)
        )
    )
    index = {name: position for position, name in enumerate(batch.headers)}
    date_values = [row.raw[index[mapping.date_column]] for row in rows[:500]]
    order = maps.guess_date_order(date_values)
    latest = today + timedelta(days=MAX_DAYS_AHEAD)

    for done, row in enumerate(rows, start=1):
        cells = {name: row.raw[position] for name, position in index.items()}
        result = maps.convert_row(
            cells,
            mapping,
            date_order=order,
            currency=currency,
            categories=categories,
            earliest=EARLIEST_DATE,
            latest=latest,
        )
        row.status, row.parsed, row.error = RowStatus(result.status), result.parsed, result.error
        row.duplicate_of, row.include = None, result.status == "valid"
        if done % _CHUNK == 0:
            progress(done)

    _flag_duplicates(session, business, [row for row in rows if row.status is RowStatus.VALID])
    batch.status = BatchStatus.READY
    batch.processed_rows = len(rows)
    session.commit()


def _flag_duplicates(session: Session, business: Business, rows: list[ImportRow]) -> None:
    if not rows:
        return
    days = [date.fromisoformat(row.parsed["occurred_on"]) for row in rows if row.parsed]
    existing: dict[tuple[str, str, str, str], uuid.UUID] = {}
    for tx in session.scalars(
        select(Transaction).where(
            Transaction.business_id == business.id,
            Transaction.archived_at.is_(None),
            Transaction.occurred_on.between(min(days), max(days)),
        )
    ):
        key = maps.duplicate_key(
            {
                "occurred_on": tx.occurred_on.isoformat(),
                "amount": tx.amount,
                "counterparty": tx.counterparty,
                "description": tx.description,
            }
        )
        existing.setdefault(key, tx.id)
    seen: dict[tuple[str, str, str, str], int] = {}
    for row in rows:
        assert row.parsed is not None  # noqa: S101 - valid rows always have parsed values
        key = maps.duplicate_key(row.parsed)
        if key in existing:
            row.status, row.duplicate_of, row.include = (
                RowStatus.DUPLICATE,
                str(existing[key]),
                False,
            )
        elif key in seen:
            row.status, row.duplicate_of, row.include = (
                RowStatus.DUPLICATE,
                f"line {seen[key]}",
                False,
            )
        else:
            seen[key] = row.line


def set_include(
    session: Session, batch: ImportBatch, row_id: uuid.UUID, include: bool
) -> ImportRow:
    if batch.status is not BatchStatus.READY:
        raise ConflictError("This import can no longer be changed.", code="import_locked")
    row = session.scalar(
        select(ImportRow).where(ImportRow.id == row_id, ImportRow.batch_id == batch.id)
    )
    if row is None:
        raise NotFoundError("Row not found.")
    if row.status not in {RowStatus.VALID, RowStatus.DUPLICATE}:
        raise ConflictError(
            "Only valid or duplicate rows can be included.", code="row_not_importable"
        )
    row.include = include
    session.commit()
    return row


def start_confirm(session: Session, batch: ImportBatch) -> None:
    if batch.status is not BatchStatus.READY:
        raise ConflictError("This import isn't ready to confirm.", code="import_locked")
    batch.status = BatchStatus.CONFIRMING
    batch.processed_rows = 0
    session.commit()


def confirm(
    session: Session, batch_id: uuid.UUID, actor_id: uuid.UUID, progress: Callable[[int], None]
) -> None:
    """Creates every included row as a transaction, in one database transaction."""
    batch = session.get_one(ImportBatch, batch_id)
    business = session.get_one(Business, batch.business_id)
    currency = require_profile(business).base_currency
    rows = list(
        session.scalars(
            select(ImportRow)
            .where(
                ImportRow.batch_id == batch.id,
                ImportRow.include.is_(True),
                ImportRow.status.in_([RowStatus.VALID, RowStatus.DUPLICATE]),
            )
            .order_by(ImportRow.line)
        )
    )
    transactions: list[dict[str, Any]] = []
    audits: list[dict[str, Any]] = []
    for done, row in enumerate(rows, start=1):
        parsed = row.parsed or {}
        tx_id = uuid.uuid4()
        values = {
            "id": tx_id,
            "business_id": business.id,
            "kind": parsed["kind"],
            "occurred_on": datetime.fromisoformat(parsed["occurred_on"]).date(),
            "amount": Decimal(parsed["amount"]),
            "currency": currency,
            "category_id": uuid.UUID(parsed["category_id"]),
            "description": parsed.get("description"),
            "counterparty": parsed.get("counterparty"),
            "payment_status": PaymentStatus(parsed["payment_status"]),
            "status": TransactionStatus.POSTED,
            "source": TransactionSource.IMPORT,
            "import_batch_id": batch.id,
            "created_by": actor_id,
            "updated_by": actor_id,
        }
        transactions.append(values)
        snapshot = {
            field: json_value(values.get(field)) for field in AUDITED_FIELDS if field in values
        }
        snapshot["amount"] = format_amount(values["amount"], currency)
        audits.append(
            {
                "id": uuid.uuid4(),
                "business_id": business.id,
                "entity_type": "transaction",
                "entity_id": tx_id,
                "action": "imported",
                "actor_id": actor_id,
                "after": snapshot,
            }
        )
        row.status, row.transaction_id = RowStatus.IMPORTED, tx_id
        if done % _CHUNK == 0:
            progress(done)
    for start in range(0, len(transactions), _CHUNK):
        session.execute(insert(Transaction), transactions[start : start + _CHUNK])
        session.execute(insert(AuditEvent), audits[start : start + _CHUNK])
    batch.status = BatchStatus.CONFIRMED
    batch.processed_rows = len(rows)
    batch.confirmed_by, batch.confirmed_at = actor_id, datetime.now(UTC)
    record(
        session,
        business_id=business.id,
        entity_type=ENTITY,
        entity_id=batch.id,
        action="confirmed",
        actor_id=actor_id,
        after={"file": batch.file_name, "imported": len(rows)},
    )
    session.commit()


def revert(session: Session, business: Business, user: User, batch: ImportBatch) -> int:
    """Archives every transaction the import created (kept in history, out of every total)."""
    if batch.status is not BatchStatus.CONFIRMED:
        raise ConflictError("Only a confirmed import can be reverted.", code="import_locked")
    now = datetime.now(UTC)
    archived = list(
        session.scalars(
            update(Transaction)
            .where(
                Transaction.import_batch_id == batch.id,
                Transaction.business_id == business.id,
                Transaction.archived_at.is_(None),
            )
            .values(archived_at=now, version=Transaction.version + 1, updated_by=user.id)
            .returning(Transaction.id)
        )
    )
    if archived:
        session.execute(
            insert(AuditEvent),
            [
                {
                    "id": uuid.uuid4(),
                    "business_id": business.id,
                    "entity_type": "transaction",
                    "entity_id": tx_id,
                    "action": "archived",
                    "actor_id": user.id,
                    "before": {"archived_at": None},
                    "after": {
                        "archived_at": now.isoformat(),
                        "reason": f"import reverted: {batch.file_name}",
                    },
                }
                for tx_id in archived
            ],
        )
    batch.status, batch.reverted_by, batch.reverted_at = BatchStatus.REVERTED, user.id, now
    record(
        session,
        business_id=business.id,
        entity_type=ENTITY,
        entity_id=batch.id,
        action="reverted",
        actor_id=user.id,
        after={"file": batch.file_name, "archived": len(archived)},
    )
    session.commit()
    return len(archived)


def counts(session: Session, batch: ImportBatch) -> dict[str, int]:
    totals = dict(
        session.execute(
            select(ImportRow.status, func.count())
            .where(ImportRow.batch_id == batch.id)
            .group_by(ImportRow.status)
        )
        .tuples()
        .all()
    )
    included = session.scalar(
        select(func.count()).where(
            ImportRow.batch_id == batch.id,
            ImportRow.include.is_(True),
            ImportRow.status.in_([RowStatus.VALID, RowStatus.DUPLICATE]),
        )
    )
    return {status.value: totals.get(status, 0) for status in RowStatus} | {
        "toImport": included or 0
    }


def error_report(session: Session, batch: ImportBatch) -> str:
    """CSV of the rows that won't be imported, with the reason, for fixing and re-uploading."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Line", "Status", "Reason", *batch.headers])
    rows = session.scalars(
        select(ImportRow)
        .where(
            ImportRow.batch_id == batch.id,
            ImportRow.status.in_([RowStatus.REJECTED, RowStatus.DUPLICATE, RowStatus.SKIPPED]),
        )
        .order_by(ImportRow.line)
    )
    for row in rows:
        if row.status is RowStatus.DUPLICATE and row.include:
            continue
        reason = row.error or (
            f"Possible duplicate of {row.duplicate_of}" if row.duplicate_of else ""
        )
        writer.writerow(
            [row.line, row.status.value, reason, *(safe_cell(value) for value in row.raw)]
        )
    return out.getvalue()


STALE_AFTER = timedelta(minutes=15)


def mark_if_interrupted(session: Session, batch: ImportBatch) -> None:
    """A batch still validating/confirming with no progress for a while was cut off (e.g. the
    server restarted). A confirm runs in one database transaction, so nothing half-imported
    exists; the user just uploads again."""
    working = {BatchStatus.VALIDATING, BatchStatus.CONFIRMING}
    if batch.status in working and batch.updated_at < datetime.now(UTC) - STALE_AFTER:
        batch.status = BatchStatus.FAILED
        batch.error = "Processing was interrupted. Please upload the file again."
        session.commit()


def run_in_background(
    session_factory: sessionmaker[Session],
    batch_id: uuid.UUID,
    job: Callable[[Session, Callable[[int], None]], None],
) -> None:
    """Runs `job` with its own session; progress is saved through a second short session."""

    def progress(done: int) -> None:
        with session_factory() as tracker:
            tracker.execute(
                update(ImportBatch).where(ImportBatch.id == batch_id).values(processed_rows=done)
            )
            tracker.commit()

    with session_factory() as session:
        try:
            job(session, progress)
        except Exception:
            logger.exception("import job failed", extra={"batch_id": str(batch_id)})
            session.rollback()
            session.execute(
                update(ImportBatch)
                .where(ImportBatch.id == batch_id)
                .values(
                    status=BatchStatus.FAILED,
                    error="Something went wrong while processing the file. Please try again.",
                )
            )
            session.commit()
