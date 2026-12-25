from enum import StrEnum

from sqlalchemy import text
from sqlalchemy.orm import Mapped, mapped_column

from app.engine.models import Behaviour, Role
from app.infrastructure.database.base import Base, BusinessListItem, active_name_index, string_enum

# What a category is for the calculation engine (CALCULATIONS.md); same values as the engine.
CategoryRole = Role
CostBehaviour = Behaviour


class CategoryKind(StrEnum):
    INCOME = "income"
    COST_OF_SALES = "cost_of_sales"  # COGS (product mode) or direct costs (service mode)
    EXPENSE = "expense"


class Category(BusinessListItem, Base):
    __tablename__ = "categories"
    __table_args__ = (active_name_index("categories", "kind"),)

    # Fixed after creation: transactions will rely on it.
    kind: Mapped[CategoryKind] = mapped_column(string_enum(CategoryKind))
    is_default: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    role: Mapped[CategoryRole | None] = mapped_column(string_enum(CategoryRole))
    # Costs only; None means the default for the kind (see CALCULATIONS.md).
    behaviour: Mapped[CostBehaviour | None] = mapped_column(string_enum(CostBehaviour))
