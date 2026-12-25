from collections.abc import Iterator

from fastapi.testclient import TestClient

from tests.conftest import TEST_ORIGIN


def _error(response_json: dict[str, object]) -> dict[str, object]:
    error = response_json["error"]
    assert isinstance(error, dict)
    return error


def test_unknown_route_uses_error_envelope(client: TestClient) -> None:
    response = client.get("/api/v1/does-not-exist")
    assert response.status_code == 404
    error = _error(response.json())
    assert error["code"] == "not_found"
    assert error["requestId"] == response.headers["X-Request-ID"]


def test_method_not_allowed(client: TestClient) -> None:
    response = client.delete("/health")
    assert response.status_code == 405
    assert _error(response.json())["code"] == "method_not_allowed"


def test_app_error_maps_to_status_and_code(client: TestClient) -> None:
    response = client.get("/_test/missing")
    assert response.status_code == 404
    assert _error(response.json()) | {"requestId": None} == {
        "code": "widget_not_found",
        "message": "Widget not found.",
        "requestId": None,
    }


def test_unexpected_error_is_generic_and_keeps_cors(client: TestClient) -> None:
    response = client.get("/_test/boom", headers={"Origin": TEST_ORIGIN})
    assert response.status_code == 500
    assert _error(response.json())["code"] == "internal_error"
    assert "hunter2" not in response.text
    assert "internal detail" not in response.text
    assert response.headers["access-control-allow-origin"] == TEST_ORIGIN
    assert response.headers["X-Request-ID"]


def test_validation_errors_do_not_echo_input(client: TestClient) -> None:
    response = client.post("/_test/echo", json={"displayName": "A", "amount": "secret-value"})
    assert response.status_code == 422
    error = _error(response.json())
    assert error["code"] == "validation_error"
    assert error["details"] == [
        {"field": "body.amount", "message": error["details"][0]["message"], "type": "int_parsing"}  # type: ignore[index]
    ]
    assert "secret-value" not in response.text


def test_unknown_fields_rejected(client: TestClient) -> None:
    response = client.post(
        "/_test/echo", json={"displayName": "A", "amount": 1, "ownerUserId": "someone-else"}
    )
    assert response.status_code == 422
    assert _error(response.json())["details"][0]["type"] == "extra_forbidden"  # type: ignore[index]


def test_malformed_json_rejected(client: TestClient) -> None:
    response = client.post(
        "/_test/echo", content=b"{not json", headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert _error(response.json())["code"] == "validation_error"


def test_oversized_body_rejected_by_content_length(client: TestClient) -> None:
    response = client.post(
        "/_test/echo", content=b"x" * 2048, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 413
    assert _error(response.json())["code"] == "request_too_large"


def test_oversized_chunked_body_rejected(client: TestClient) -> None:
    def chunks() -> Iterator[bytes]:
        for _ in range(8):
            yield b"x" * 256

    response = client.post(
        "/_test/echo", content=chunks(), headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 413
    assert _error(response.json())["code"] == "request_too_large"


def test_valid_request_succeeds(client: TestClient) -> None:
    response = client.post("/_test/echo", json={"displayName": " A ", "amount": 3})
    assert response.status_code == 200
    assert response.json() == {"displayName": "A", "amount": 3}
