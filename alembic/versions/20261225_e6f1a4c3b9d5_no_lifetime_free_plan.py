"""No lifetime free plan: after the 15-day trial the account is locked until it pays

Revision ID: e6f1a4c3b9d5
Revises: d5e9f3b2a8c4
Create Date: 2026-12-25 00:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'e6f1a4c3b9d5'
down_revision: str | None = 'd5e9f3b2a8c4'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The Free plan can't be chosen any more (an old Free subscription counts as no plan).
    op.execute(sa.text("UPDATE plans SET active = false WHERE code = 'free'"))


def downgrade() -> None:
    op.execute(sa.text("UPDATE plans SET active = true WHERE code = 'free'"))
