from fastapi.testclient import TestClient

from tests.conftest import TEST_ORIGIN


def test_preflight_from_allowed_origin(client: TestClient) -> None:
    response = client.options(
        "/api/v1/users/me",
        headers={
            "Origin": TEST_ORIGIN,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == TEST_ORIGIN
    assert "access-control-allow-credentials" not in response.headers


def test_preflight_from_unknown_origin_refused(client: TestClient) -> None:
    response = client.options(
        "/api/v1/users/me",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


def test_simple_request_from_unknown_origin_gets_no_cors_headers(client: TestClient) -> None:
    response = client.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in response.headers


def test_request_id_generated(client: TestClient) -> None:
    request_id = client.get("/health").headers["X-Request-ID"]
    assert len(request_id) == 32


def test_well_formed_upstream_request_id_propagated(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "render-trace-0001"})
    assert response.headers["X-Request-ID"] == "render-trace-0001"


def test_malformed_upstream_request_id_replaced(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "x<script>"})
    assert response.headers["X-Request-ID"] != "x<script>"
