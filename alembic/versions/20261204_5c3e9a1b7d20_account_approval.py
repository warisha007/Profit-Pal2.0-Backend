"""Account approval: a 'pending' account status.

Revision ID: 5c3e9a1b7d20
Revises: 409272df4b45
Create Date: 2026-12-04
"""

from collections.abc import Sequence

from alembic import op

revision: str = "5c3e9a1b7d20"
down_revision: str | None = "409272df4b45"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BEFORE = ("active", "deactivated", "suspended", "deleted")
_AFTER = ("active", "pending", "deactivated", "suspended", "deleted")


def _check(values: tuple[str, ...]) -> None:
    op.drop_constraint("accountstatus", "users", type_="check")  # -> ck_users_accountstatus
    listed = ", ".join(f"'{v}'" for v in values)
    op.create_check_constraint("accountstatus", "users", f"status IN ({listed})")


def upgrade() -> None:
    _check(_AFTER)


def downgrade() -> None:
    # Pending accounts can't exist before this revision: they become deactivated.
    op.execute("UPDATE users SET status = 'deactivated' WHERE status = 'pending'")
    _check(_BEFORE)
