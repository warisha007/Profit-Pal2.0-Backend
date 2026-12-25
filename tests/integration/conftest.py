"""Integration tests against a real PostgreSQL database.

Set TEST_DATABASE_URL (or put it in .env.test). The database name must end in `_test`:
these tests migrate the schema and empty every table, so they refuse to touch anything else.
Without TEST_DATABASE_URL the tests are skipped, never pointed at another database.
"""

import os
from collections.abc import Iterator
from urllib.parse import urlsplit

import pytest
from alembic import command
from alembic.config import Config
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.api.dependencies import CurrentBusiness, SuperAdmin
from app.core.config import Settings
from app.infrastructure.database.models import Base
from app.infrastructure.database.session import create_db_engine, create_session_factory
from app.main import create_app
from tests.conftest import BACKEND_DIR, SettingsFactory

pytestmark = pytest.mark.integration


def _test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    database_name = urlsplit(url).path.lstrip("/")
    if not database_name.endswith("_test"):
        pytest.exit(f"Refusing to run: database '{database_name}' does not end in '_test'.")
    return url


def alembic_config(database_url: str) -> Config:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.attributes["database_url"] = database_url
    return config


@pytest.fixture(scope="session")
def integration_settings(settings_factory: SettingsFactory) -> Settings:
    return settings_factory(database_url=_test_database_url(), database_connect_timeout_seconds=5)


@pytest.fixture(scope="session")
def engine(integration_settings: Settings) -> Iterator[Engine]:
    url = integration_settings.database_url.get_secret_value()
    command.upgrade(alembic_config(url), "head")
    db_engine = create_db_engine(integration_settings)
    # Migrations seed the starter plans; every test starts from empty tables, the first included.
    tables = ", ".join(table.name for table in reversed(Base.metadata.sorted_tables))
    with db_engine.begin() as connection:
        connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    yield db_engine
    db_engine.dispose()


@pytest.fixture(autouse=True)
def _clean_tables(engine: Engine) -> Iterator[None]:
    yield
    tables = ", ".join(table.name for table in reversed(Base.metadata.sorted_tables))
    with engine.begin() as connection:
        connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


@pytest.fixture
def session_factory(engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(engine)


@pytest.fixture
def db(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    with session_factory() as session:
        yield session


def _authorization_probe_routes() -> APIRouter:
    """Exercise the tenant and role dependencies the way future module routes will."""
    router = APIRouter(prefix="/_test")

    @router.get("/my-business")
    def my_business(business: CurrentBusiness) -> dict[str, str]:
        return {"id": str(business.id), "name": business.name}

    @router.get("/admin-only")
    def admin_only(admin: SuperAdmin) -> dict[str, str]:
        return {"email": admin.email}

    return router


@pytest.fixture
def app(integration_settings: Settings, engine: Engine) -> FastAPI:
    application = create_app(integration_settings)
    application.include_router(_authorization_probe_routes())
    return application


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
