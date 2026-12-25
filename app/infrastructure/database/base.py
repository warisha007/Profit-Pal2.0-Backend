"""Declarative base and column conventions shared by every ORM model."""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Computed, DateTime, Enum, ForeignKey, Index, MetaData, String, func, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Deterministic constraint names keep Alembic autogenerate diffs stable and readable.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class UUIDPrimaryKeyMixin:
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)


class TimestampMixin:
    """Timezone-aware audit timestamps, set by the database clock."""

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


def string_enum(enum_cls: type[StrEnum], length: int = 32) -> Enum:
    """Store an enum as its string value in VARCHAR plus a CHECK constraint.

    Preferred over native PostgreSQL ENUM types, which need dedicated migrations to change.
    """
    return Enum(
        enum_cls,
        native_enum=False,
        create_constraint=True,
        length=length,
        validate_strings=True,
        values_callable=lambda members: [member.value for member in members],
        name=enum_cls.__name__.lower(),
    )


class BusinessScopedMixin:
    """A row owned by one business (the tenant). Every query must filter by `business_id`."""

    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="RESTRICT"))


class ArchivableMixin:
    """Archived instead of deleted: financial records will keep referring to these rows."""

    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NamedMixin:
    name: Mapped[str] = mapped_column(String(120))
    # Lower-cased copy maintained by PostgreSQL, for case-insensitive uniqueness.
    name_key: Mapped[str] = mapped_column(String(120), Computed("lower(name)", persisted=True))


class BusinessRow(UUIDPrimaryKeyMixin, BusinessScopedMixin):
    """A row with an ID, owned by one business. Look it up with `app.shared.lists.get_item`."""


class BusinessListItem(BusinessRow, NamedMixin, ArchivableMixin, TimestampMixin):
    """Columns shared by every per-business list (categories, products, tax rates, ...)."""


def active_name_index(table: str, *scope: str) -> Index:
    """Names are unique per business (and `scope`) among active rows, ignoring letter case."""
    return Index(
        f"uq_{table}_active_name",
        "business_id",
        *scope,
        "name_key",
        unique=True,
        postgresql_where=text("archived_at IS NULL"),
    )
