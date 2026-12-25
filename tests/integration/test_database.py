from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import Engine, inspect, text
from sqlalchemy.orm import Session

from app.infrastructure.database.models import Base
from tests.integration.conftest import alembic_config


def test_database_health_ok(client: TestClient) -> None:
    response = client.get("/health/db")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


def test_statement_timeout_applied_per_transaction(db: Session) -> None:
    assert db.execute(text("SHOW statement_timeout")).scalar_one() == "15s"


def test_models_match_migrations(engine: Engine) -> None:
    """Fails if a model changed without a matching Alembic migration."""
    with engine.connect() as connection:
        diff = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    assert diff == []


def test_every_table_has_row_level_security(db: Session) -> None:
    """Supabase's Data API must never reach our tables: each one needs RLS enabled."""
    unprotected = db.execute(
        text(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND NOT c.relrowsecurity"
        )
    ).scalars()
    assert list(unprotected) == []


def test_migrations_downgrade_and_upgrade_cleanly(engine: Engine) -> None:
    url = engine.url.render_as_string(hide_password=False)
    config = alembic_config(url)
    command.downgrade(config, "base")
    assert set(inspect(engine).get_table_names()) <= {"alembic_version"}
    command.upgrade(config, "head")
    assert {"users", "businesses"} <= set(inspect(engine).get_table_names())
