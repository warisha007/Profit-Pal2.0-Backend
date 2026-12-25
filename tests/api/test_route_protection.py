"""Guard rail for every current and future module: all /api/v1 routes require a valid token.

Routes are discovered from the OpenAPI schema (FastAPI's public route description), so new
endpoints are covered automatically.
"""

import re

import pytest
from fastapi.testclient import TestClient

from app.api.router import API_V1_PREFIX
from app.main import create_app
from tests.conftest import SettingsFactory, TokenFactory, bearer

_HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
_PATH_PARAM = re.compile(r"\{[^}]+\}")
_DUMMY_PATH_VALUE = "00000000-0000-0000-0000-000000000000"


# Payment-provider webhooks carry no token: the provider signs each one instead. A request without
# a valid signature is refused (tests/integration/test_billing.py).
@pytest.fixture(scope="module")
def routes(settings_factory: SettingsFactory) -> list[tuple[str, str]]:
    paths = create_app(settings_factory()).openapi()["paths"]
    found = [
        (method.upper(), _PATH_PARAM.sub(_DUMMY_PATH_VALUE, path))
        for path, operations in paths.items()
        if path.startswith(API_V1_PREFIX) and not path.startswith(f"{API_V1_PREFIX}/webhooks/")
        for method in operations
        if method in _HTTP_METHODS
    ]
    assert found, "expected at least one /api/v1 route"
    return found


def test_every_api_route_rejects_missing_token(
    client: TestClient, routes: list[tuple[str, str]]
) -> None:
    for method, path in routes:
        response = client.request(method, path, json={})
        assert response.status_code == 401, f"{method} {path} is not protected"


def test_every_api_route_rejects_expired_token(
    client: TestClient, routes: list[tuple[str, str]], make_token: TokenFactory
) -> None:
    expired = bearer(make_token(expires_in=-120))
    for method, path in routes:
        response = client.request(method, path, json={}, headers=expired)
        assert response.status_code == 401, f"{method} {path} accepted an expired token"
