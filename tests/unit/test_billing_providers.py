"""Provider signature checks and event parsing (no network)."""

import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.modules.billing import entitlements
from app.modules.billing.providers.adapters import PaddleProvider
from app.modules.billing.providers.base import InvalidSignatureError
from app.modules.billing.providers.polar import PolarProvider
from app.modules.platform.models import Subscription, SubscriptionStatus
from tests.conftest import SettingsFactory

BODY = json.dumps({"event_id": "evt_1", "event_type": "transaction.completed"}).encode()


def paddle_header(secret: str, body: bytes, ts: int | None = None, *extra: str) -> dict[str, str]:
    ts = ts or int(time.time())
    h1 = hmac.new(secret.encode(), f"{ts}:".encode() + body, hashlib.sha256).hexdigest()
    return {"Paddle-Signature": ";".join([f"ts={ts}", f"h1={h1}", *extra])}


def test_paddle_signature(settings_factory: SettingsFactory) -> None:
    paddle = PaddleProvider(settings_factory(paddle_api_key="k", paddle_webhook_secret="whsec"))
    paddle.verify(paddle_header("whsec", BODY), BODY)
    paddle.verify(paddle_header("whsec", BODY, None, "h1=old-secret-signature"), BODY)  # rotation
    for bad in (
        paddle_header("other", BODY),  # wrong secret
        paddle_header("whsec", BODY + b" "),  # body changed
        paddle_header("whsec", BODY, int(time.time()) - 3600),  # an old, replayed request
        {},
        {"Paddle-Signature": "garbage"},
    ):
        with pytest.raises(InvalidSignatureError):
            paddle.verify(bad, BODY)
    with pytest.raises(InvalidSignatureError):
        paddle.verify(paddle_header("whsec", BODY), BODY + b" ")


def test_paddle_events(settings_factory: SettingsFactory) -> None:
    paddle = PaddleProvider(settings_factory(paddle_api_key="k", paddle_webhook_secret="s"))
    business, plan = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
    completed = paddle.parse(
        {
            "event_id": "evt_a",
            "event_type": "transaction.completed",
            "occurred_at": "2026-12-09T10:00:00Z",
            "data": {
                "id": "txn_1",
                "subscription_id": "sub_1",
                "currency_code": "USD",
                "custom_data": {"businessId": business, "planId": plan, "interval": "yearly"},
                "details": {"totals": {"total": "2500"}},
                "billing_period": {"ends_at": "2027-12-09T10:00:00Z"},
                "payments": [
                    {
                        "payment_method_id": "paymtd_1",
                        "method_details": {
                            "card": {
                                "type": "visa",
                                "last4": "4242",
                                "expiry_month": 12,
                                "expiry_year": 2030,
                            }
                        },
                    }
                ],
            },
        }
    )
    assert (completed.kind, completed.provider_payment_id, completed.amount) == (
        "payment_succeeded",
        "txn_1",
        Decimal("25"),
    )
    assert (
        str(completed.business_id) == business
        and completed.interval
        and completed.interval.value == "yearly"
    )
    assert completed.period_end == date(2027, 12, 9)
    assert completed.payment_method and completed.payment_method["last4"] == "4242"
    refund = paddle.parse(
        {
            "event_id": "evt_b",
            "event_type": "adjustment.updated",
            "occurred_at": "2026-12-09T10:00:00Z",
            "data": {
                "id": "adj_1",
                "action": "refund",
                "status": "approved",
                "transaction_id": "txn_1",
                "currency_code": "USD",
                "totals": {"total": "1000"},
            },
        }
    )
    assert (refund.kind, refund.refund_id, refund.refund_amount) == (
        "payment_refunded",
        "adj_1",
        Decimal("10"),
    )
    pending = paddle.parse(
        {
            "event_id": "evt_c",
            "event_type": "adjustment.updated",
            "occurred_at": "2026-12-09T10:00:00Z",
            "data": {"id": "adj_2", "action": "refund", "status": "pending_approval"},
        }
    )
    assert pending.kind == "ignored"
    assert (
        paddle.parse({"event_id": "evt_d", "event_type": "customer.created", "data": {}}).kind
        == "ignored"
    )


def polar_headers(secret: str, body: bytes, ts: int | None = None) -> dict[str, str]:
    ts = ts or int(time.time())
    digest = hmac.new(secret.encode(), f"msg_1.{ts}.".encode() + body, hashlib.sha256).digest()
    return {
        "webhook-id": "msg_1",
        "webhook-timestamp": str(ts),
        "webhook-signature": "v1,old v1," + base64.b64encode(digest).decode(),
    }


def test_polar_signature_and_events(settings_factory: SettingsFactory) -> None:
    polar = PolarProvider(settings_factory(polar_access_token="t", polar_webhook_secret="s3cret"))
    body = b'{"type": "order.paid", "data": {}}'
    polar.verify(polar_headers("s3cret", body), body)
    for bad in (
        polar_headers("wrong", body),
        polar_headers("s3cret", body, int(time.time()) - 3600),  # replay
        {},
        {"webhook-id": "msg_1", "webhook-timestamp": "1", "webhook-signature": "v1,abc"},
    ):
        with pytest.raises(InvalidSignatureError):
            polar.verify(bad, body)
    with pytest.raises(InvalidSignatureError):
        polar.verify(polar_headers("s3cret", body), body + b"x")
    business = "11111111-1111-1111-1111-111111111111"
    paid = polar.parse(
        {
            "type": "order.paid",
            "timestamp": "2026-12-16T10:00:00Z",
            "data": {
                "id": "ord_1",
                "subscription_id": "sub_1",
                "total_amount": 2000,
                "currency": "usd",
                "metadata": {"businessId": business, "interval": "monthly"},
                "subscription": {"current_period_end": "2027-01-16T10:00:00Z"},
            },
        }
    )
    assert (paid.kind, paid.provider_payment_id, paid.provider_subscription_id) == (
        "payment_succeeded",
        "ord_1",
        "sub_1",
    )
    assert (paid.amount, paid.currency, str(paid.business_id)) == (Decimal(20), "USD", business)
    assert paid.period_end == date(2027, 1, 16)
    revoked = polar.parse({"type": "subscription.revoked", "data": {"id": "sub_1"}})
    assert (revoked.kind, revoked.cancel_immediately) == ("subscription_canceled", True)
    canceled = polar.parse({"type": "subscription.canceled", "data": {"id": "sub_1"}})
    assert (canceled.kind, canceled.cancel_immediately) == ("subscription_canceled", False)
    assert polar.parse({"type": "subscription.past_due", "data": {"id": "sub_1"}}).kind == (
        "payment_failed"
    )
    assert polar.parse({"type": "customer.updated", "data": {}}).kind == "ignored"
    assert not PolarProvider(settings_factory()).configured()


def sub(status: SubscriptionStatus, *, end: date | None, **fields: object) -> Subscription:
    s = Subscription(status=status, current_period_end=end)
    for key, value in fields.items():
        setattr(s, key, value)
    return s


def test_entitlement_states() -> None:
    today = datetime.now(UTC).date()
    day = timedelta(days=1)
    effective = entitlements._effective
    assert effective(None, today, 7)[:2] == (False, "free")
    assert effective(sub(SubscriptionStatus.ACTIVE, end=today + day), today, 7)[:2] == (
        True,
        "active",
    )
    assert effective(
        sub(SubscriptionStatus.TRIAL, end=today + day, trial_ends_at=today + day), today, 7
    )[:2] == (True, "trial")
    # A trial that ended unpaid has no grace period.
    assert effective(
        sub(SubscriptionStatus.TRIAL, end=today - day, trial_ends_at=today - day), today, 7
    )[:2] == (False, "free")
    assert effective(
        sub(SubscriptionStatus.PAST_DUE, end=today - day, trial_ends_at=today - day), today, 7
    )[:2] == (False, "free")
    # A paid period that ended: grace for N days, then Free.
    assert effective(sub(SubscriptionStatus.ACTIVE, end=today - 3 * day), today, 7)[:2] == (
        True,
        "grace",
    )
    assert effective(sub(SubscriptionStatus.ACTIVE, end=today - 8 * day), today, 7)[:2] == (
        False,
        "free",
    )
    assert effective(
        sub(SubscriptionStatus.ACTIVE, end=today - day, cancel_at_period_end=True), today, 7
    )[:2] == (False, "free")
    assert effective(
        sub(SubscriptionStatus.PAST_DUE, end=today, grace_until=today + day), today, 7
    )[:2] == (True, "grace")
    assert effective(
        sub(SubscriptionStatus.PAST_DUE, end=today, grace_until=today - day), today, 7
    )[:2] == (False, "free")
    assert effective(sub(SubscriptionStatus.CANCELLED, end=today + day), today, 7)[:2] == (
        False,
        "free",
    )
