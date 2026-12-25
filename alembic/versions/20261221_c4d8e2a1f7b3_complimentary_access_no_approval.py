"""Free use for people the super admin chooses; no manual approval of new accounts

Revision ID: c4d8e2a1f7b3
Revises: a3c7e1f09b42
Create Date: 2026-12-21 00:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'c4d8e2a1f7b3'
down_revision: str | None = 'a3c7e1f09b42'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'complimentary_access',
        sa.Column('email', sa.String(length=320), nullable=False),
        sa.Column('note', sa.String(length=200), nullable=True),
        sa.Column('granted_by', sa.Uuid(), nullable=True),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['granted_by'], ['users.id'], name=op.f('fk_complimentary_access_granted_by_users'), ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_complimentary_access')),
        sa.UniqueConstraint('email', name=op.f('uq_complimentary_access_email')),
    )
    # Every table is locked from Supabase's Data API: RLS on, no policies.
    op.execute('ALTER TABLE "complimentary_access" ENABLE ROW LEVEL SECURITY')
    # Everyone waiting for approval is let in, and the approval setting goes away.
    conn = op.get_bind()
    conn.execute(sa.text("UPDATE users SET status = 'active' WHERE status = 'pending'"))
    conn.execute(sa.text("DELETE FROM platform_settings WHERE key = 'require_account_approval'"))


def downgrade() -> None:
    op.drop_table('complimentary_access')
