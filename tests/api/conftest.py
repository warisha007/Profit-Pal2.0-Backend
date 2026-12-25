"""API tests run the full middleware and error-handling stack, without a database.

A few routes that exist only in tests exercise failure paths (validation, unexpected errors).
"""

from collections.abc import Iterator

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from app.core.exceptions import NotFoundError
from app.main import create_app
from app.shared.schemas import RequestSchema
from tests.conftest import SettingsFactory


class EchoRequest(RequestSchema):
    display_name: str
    amount: int


def _test_routes() -> APIRouter:
    router = APIRouter(prefix="/_test")

    @router.post("/echo")
    def echo(body: EchoRequest) -> dict[str, object]:
        return {"displayName": body.display_name, "amount": body.amount}

    @router.get("/boom")
    def boom() -> None:
        raise RuntimeError("internal detail: password=hunter2 at db.internal:5432")

    @router.get("/missing")
    def missing() -> None:
        raise NotFoundError("Widget not found.", code="widget_not_found")

    return router


@pytest.fixture
def app(settings_factory: SettingsFactory) -> FastAPI:
    application = create_app(settings_factory())
    application.include_router(_test_routes())
    return application


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
