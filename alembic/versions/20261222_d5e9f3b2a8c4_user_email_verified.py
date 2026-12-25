"""Remember whether an account's email was confirmed (email-based free use needs it)

Revision ID: d5e9f3b2a8c4
Revises: c4d8e2a1f7b3
Create Date: 2026-12-22 00:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'd5e9f3b2a8c4'
down_revision: str | None = 'c4d8e2a1f7b3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('users', sa.Column('email_verified', sa.Boolean(), server_default=sa.text('false'), nullable=False))


def downgrade() -> None:
    op.drop_column('users', 'email_verified')
