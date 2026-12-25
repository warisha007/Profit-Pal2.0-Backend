import json
import logging

from app.core.logging import REDACTED, JsonFormatter, RequestContextFilter, redact, redact_text
from app.core.request_context import bind_request_id, reset_request_id, resolve_request_id


def test_bearer_tokens_and_jwts_redacted() -> None:
    text = "auth header Bearer abc.def.ghi and token eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl"
    redacted = redact_text(text)
    assert "abc.def.ghi" not in redacted
    assert "eyJzdWIiOi" not in redacted


def test_credentials_in_urls_redacted() -> None:
    redacted = redact_text("connect: postgresql+psycopg://admin:s3cret@db.ref.supabase.co/postgres")
    assert "s3cret" not in redacted
    assert "admin" not in redacted
    assert "db.ref.supabase.co/postgres" in redacted


def test_sensitive_keys_redacted_recursively() -> None:
    data = {"user": "a", "password": "x", "nested": {"api_key": "y", "items": [{"token": "z"}]}}
    assert redact(data) == {
        "user": "a",
        "password": REDACTED,
        "nested": {"api_key": REDACTED, "items": [{"token": REDACTED}]},
    }


def test_json_formatter_includes_request_id_and_redacts_extras() -> None:
    record = logging.LogRecord("app.test", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    record.password = "hunter2"
    record.status = 200
    context = bind_request_id("req-12345678")
    try:
        RequestContextFilter().filter(record)
    finally:
        reset_request_id(context)

    payload = json.loads(JsonFormatter().format(record))
    assert payload["message"] == "hello world"
    assert payload["request_id"] == "req-12345678"
    assert payload["password"] == REDACTED
    assert payload["status"] == 200


def test_request_id_resolution() -> None:
    assert resolve_request_id("upstream-id-123") == "upstream-id-123"
    for unsafe in (None, "", "short", "bad id\nINJECTED log line", "x" * 65):
        minted = resolve_request_id(unsafe)
        assert len(minted) == 32
        assert minted != unsafe
