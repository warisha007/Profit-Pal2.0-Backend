import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.businesses.models import BusinessType
from app.modules.categories.defaults import DEFAULT_CATEGORIES, DEFAULT_ROLES
from app.modules.categories.models import Category


def seed_default_categories(session: Session, business_id: uuid.UUID, mode: BusinessType) -> None:
    """Adds the mode's default categories that the business does not have yet (active or
    archived, so a category the user archived is not brought back). Caller commits."""
    existing = {
        (kind, key)
        for kind, key in session.execute(
            select(Category.kind, Category.name_key).where(Category.business_id == business_id)
        )
    }
    for kind, names in DEFAULT_CATEGORIES[mode].items():
        for name in names:
            if (kind, name.lower()) not in existing:
                session.add(
                    Category(
                        business_id=business_id,
                        kind=kind,
                        name=name,
                        is_default=True,
                        role=DEFAULT_ROLES.get(name.lower()),
                    )
                )
