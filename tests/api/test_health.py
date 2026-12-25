from fastapi.testclient import TestClient


def test_liveness(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": "0.1.0"}


def test_database_health_reports_unavailable_without_leaking_details(client: TestClient) -> None:
    response = client.get("/health/db")  # test settings point at an unreachable database
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "database": "unavailable"}
    for secret in ("127.0.0.1", "nobody", "hunter2", "unreachable_test"):
        assert secret not in response.text


def test_security_headers_present(client: TestClient) -> None:
    headers = client.get("/health").headers
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert headers["Cache-Control"] == "no-store"
    assert "Strict-Transport-Security" not in headers  # only in production
    assert headers["Content-Security-Policy"].startswith("default-src 'none'")
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert "camera=()" in headers["Permissions-Policy"]


def test_openapi_lists_versioned_routes(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert "/api/v1/users/me" in paths
    assert "/health/db" in paths
