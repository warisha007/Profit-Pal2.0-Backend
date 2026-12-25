"""Authentication failures are decided before any database access, so no DB is needed here."""

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import SettingsFactory, TokenFactory, bearer

ME = "/api/v1/users/me"


def test_missing_token(client: TestClient) -> None:
    response = client.get(ME)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "authentication_required"


def test_non_bearer_scheme(client: TestClient) -> None:
    response = client.get(ME, headers={"Authorization": "Basic dXNlcjpwYXNz"})
    assert response.status_code == 401


@pytest.mark.parametrize(
    "overrides",
    [{"expires_in": -120}, {"aud": "another-api"}, {"iss": "https://evil.example"}],
    ids=["expired", "wrong-audience", "wrong-issuer"],
)
def test_rejected_tokens(
    client: TestClient, make_token: TokenFactory, overrides: dict[str, object]
) -> None:
    response = client.get(ME, headers=bearer(make_token(**overrides)))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_token"


def test_garbage_token(client: TestClient) -> None:
    response = client.get(ME, headers=bearer("definitely.not.valid"))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_token"


def test_unreachable_key_server_is_503_not_401(
    settings_factory: SettingsFactory, make_token: TokenFactory
) -> None:
    settings = settings_factory(
        auth_jwks_file=None,
        auth_jwks_url="http://127.0.0.1:1/.well-known/jwks.json",
        auth_jwks_timeout_seconds=1,
    )
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        response = client.get(ME, headers=bearer(make_token()))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "service_unavailable"
