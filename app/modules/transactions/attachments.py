"""Receipts and invoices attached to transactions."""

import re
import unicodedata
import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.infrastructure.storage import FileStorage
from app.modules.audit import service as audit
from app.modules.businesses.models import Business
from app.modules.transactions.models import Attachment, Transaction
from app.modules.users.models import User

ENTITY = "attachment"
MAX_PER_TRANSACTION = 20
# The type is decided by the file's first bytes, never by its name or the browser's claim.
_SIGNATURES: tuple[tuple[bytes, str, str], ...] = (
    (b"%PDF-", "application/pdf", "pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
)


def detect_type(data: bytes) -> tuple[str, str] | None:
    for signature, content_type, extension in _SIGNATURES:
        if data.startswith(signature):
            return content_type, extension
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


def safe_file_name(name: str | None, extension: str) -> str:
    """Display name only (storage paths are generated). No folders or control characters."""
    base = re.split(r"[\\/]", name or "")[-1]
    base = "".join(char for char in base if unicodedata.category(char)[0] != "C").strip(" .")
    return (base or f"attachment.{extension}")[:255]


def _invalid(message: str) -> UnprocessableError:
    return UnprocessableError(
        message, details=[{"field": "file", "message": message, "type": "invalid"}]
    )


def add_attachment(
    session: Session,
    storage: FileStorage,
    business: Business,
    actor: User,
    transaction: Transaction,
    *,
    file_name: str | None,
    data: bytes,
    max_bytes: int,
) -> Attachment:
    if not data:
        raise _invalid("The file is empty.")
    if len(data) > max_bytes:
        raise _invalid(f"Files can be at most {max_bytes // 1_048_576} MB.")
    detected = detect_type(data)
    if detected is None:
        raise _invalid("Only PDF, JPG, PNG and WEBP files can be attached.")
    content_type, extension = detected
    count = session.scalar(
        select(func.count()).where(
            Attachment.transaction_id == transaction.id, Attachment.archived_at.is_(None)
        )
    )
    if (count or 0) >= MAX_PER_TRANSACTION:
        raise ConflictError(
            f"A transaction can have at most {MAX_PER_TRANSACTION} attachments.", code="list_full"
        )

    attachment_id = uuid.uuid4()
    path = f"{business.id}/{transaction.id}/{attachment_id}.{extension}"
    storage.put(path, data, content_type)
    attachment = Attachment(
        id=attachment_id,
        business_id=business.id,
        transaction_id=transaction.id,
        file_name=safe_file_name(file_name, extension),
        content_type=content_type,
        size_bytes=len(data),
        storage_path=path,
        created_by=actor.id,
    )
    session.add(attachment)
    audit.record(
        session,
        business_id=business.id,
        entity_type="transaction",
        entity_id=transaction.id,
        action="attached",
        actor_id=actor.id,
        after={"attachment": attachment.file_name},
    )
    return attachment


def remove_attachment(
    session: Session, business: Business, actor: User, attachment: Attachment
) -> None:
    if attachment.archived_at is not None:
        return
    attachment.archived_at = datetime.now(UTC)
    audit.record(
        session,
        business_id=business.id,
        entity_type="transaction",
        entity_id=attachment.transaction_id,
        action="detached",
        actor_id=actor.id,
        before={"attachment": attachment.file_name},
    )


def get_attachment(
    session: Session, business: Business, transaction_id: uuid.UUID, attachment_id: uuid.UUID
) -> Attachment:
    attachment = session.scalar(
        select(Attachment).where(
            Attachment.id == attachment_id,
            Attachment.transaction_id == transaction_id,
            Attachment.business_id == business.id,
            Attachment.archived_at.is_(None),
        )
    )
    if attachment is None:
        raise NotFoundError("Attachment not found.")
    return attachment
