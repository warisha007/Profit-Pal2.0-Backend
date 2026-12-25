import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.engine.models import AllocationBasis, Dimension
from app.infrastructure.database.base import Base, BusinessRow, TimestampMixin, string_enum


class CostAllocation(BusinessRow, TimestampMixin, Base):
    """The business's overhead allocation rule (at most one; none means the default rule)."""

    __tablename__ = "cost_allocations"
    __table_args__ = (UniqueConstraint("business_id", name="uq_cost_allocations_business"),)

    basis: Mapped[AllocationBasis] = mapped_column(string_enum(AllocationBasis))
    target: Mapped[Dimension] = mapped_column(string_enum(Dimension))
    category_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)  # empty: all fixed costs
    manual: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)  # item id -> percent
    updated_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))

    def manual_percents(self) -> dict[uuid.UUID, Decimal]:
        return {uuid.UUID(key): Decimal(str(value)) for key, value in self.manual.items()}
