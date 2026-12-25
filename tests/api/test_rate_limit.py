import pytest
from fastapi.testclient import TestClient

from app.core.rate_limit import FixedWindowLimiter, RateLimits
from app.main import create_app
from tests.conftest import SettingsFactory


def test_a_window_allows_its_limit_then_refuses_until_it_resets() -> None:
    limiter = FixedWindowLimiter(limit=3, window=60)
    assert [limiter.hit("a", now=0.0)[0] for _ in range(4)] == [True, True, True, False]
    assert limiter.hit("b", now=0.0)[0]  # another key has its own count
    allowed, retry = limiter.hit("a", now=10.0)
    assert not allowed and 1 <= retry <= 51
    assert limiter.hit("a", now=61.0)[0]  # a new window


def test_memory_stays_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.core.rate_limit._MAX_KEYS", 10)
    limiter = FixedWindowLimiter(limit=1, window=60)
    for i in range(100):
        limiter.hit(f"key-{i}", now=0.0)
    assert len(limiter._hits) <= 10


def test_expensive_actions_have_a_stricter_per_account_limit() -> None:
    from app.core.exceptions import RateLimitedError

    limits = RateLimits(per_ip=100, per_user=100, heavy=2)
    limits.check_user("u1", "/api/v1/assistant/ask", "POST")
    limits.check_user("u1", "/api/v1/assistant/ask", "POST")
    with pytest.raises(RateLimitedError) as caught:
        limits.check_user("u1", "/api/v1/assistant/ask", "POST")
    assert "Retry-After" in (caught.value.headers or {})
    limits.check_user("u1", "/api/v1/assistant/history", "GET")  # reading isn't "heavy"
    limits.check_user("u2", "/api/v1/assistant/ask", "POST")  # another account is unaffected


def test_a_flood_from_one_address_gets_429_and_health_checks_are_exempt(
    settings_factory: SettingsFactory,
) -> None:
    settings = settings_factory(rate_limit_enabled=True, rate_limit_per_ip=3)
    with TestClient(create_app(settings)) as client:
        codes = [client.get("/api/v1/users/me").status_code for _ in range(5)]
        assert codes == [401, 401, 401, 429, 429]
        refused = client.get("/api/v1/users/me")
        assert refused.json()["error"]["code"] == "rate_limited"
        assert int(refused.headers["Retry-After"]) >= 1
        assert refused.headers["X-Content-Type-Options"] == "nosniff"  # still gets the headers
        assert all(client.get("/health").status_code == 200 for _ in range(10))
