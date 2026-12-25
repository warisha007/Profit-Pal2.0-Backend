"""lock tables from the Supabase Data API

Supabase publishes the `public` schema over its Data API, which anyone holding the project's
publishable key can call. ProfitPal reads and writes data only through its own API, so:

- every table gets Row-Level Security with no policies: the Data API roles see no rows;
- the Data API roles (`anon`, `authenticated`) lose all privileges on our tables, sequences
  and functions, including those created by later migrations (default privileges).

The API and the migrations connect as the table owner, which RLS does not restrict. On plain
PostgreSQL (local development, tests) the Supabase roles do not exist and are skipped.

Rule for later migrations: every new table must `ENABLE ROW LEVEL SECURITY`. The integration
suite fails if one does not.

Revision ID: b4e1c9d27a3f
Revises: 527aa826139c
Create Date: 2026-11-26 21:00:00.000000
"""

from collections.abc import Sequence

from alembic import op


revision: str = 'b4e1c9d27a3f'
down_revision: str | None = '527aa826139c'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("alembic_version", "users", "businesses")

_REVOKE_DATA_API_ROLES = """
DO $$
DECLARE
    role_name text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I', role_name);
            EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM %I', role_name);
            EXECUTE format('REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM %I', role_name);
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM %I',
                role_name);
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM %I',
                role_name);
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM %I',
                role_name);
        END IF;
    END LOOP;
END
$$;
"""


def upgrade() -> None:
    for table in _TABLES:
        op.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
    op.execute(_REVOKE_DATA_API_ROLES)


def downgrade() -> None:
    # Privileges are deliberately not re-granted: the Data API should never reach our tables.
    for table in _TABLES:
        op.execute(f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY')
