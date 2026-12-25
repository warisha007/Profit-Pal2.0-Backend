"""The provider adapters: Sandbox (development and tests) and Paddle. Polar is in polar.py.

Paddle follows Paddle Billing's documented webhook signature (`Paddle-Signature: ts=...;h1=...`,
HMAC-SHA256 of `ts:body`) and API. No real provider has been run against its sandbox yet: do that
with test keys before switching online payments on.
"""

import json
import time
import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from app.core.config import Environment, Settings
from app.modules.billing.providers.base import (
    CheckoutRequest,
    InvalidSignatureError,
    NormalizedEvent,
    ProviderNotReadyError,
    call_json,
    header,
    hmac_hex,
    same,
)
from app.modules.platform.models import BillingInterval, Plan

REPLAY_TOLERANCE_SECONDS = 300


def _uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _decimal(value: object) -> Decimal | None:
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return None


def _when(value: object) -> datetime:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass
    return datetime.now(UTC)


def _date(value: object) -> date | None:
    return _when(value).date() if isinstance(value, str) else None


def _interval(value: object) -> BillingInterval | None:
    try:
        return BillingInterval(str(value))
    except ValueError:
        return None


class SandboxProvider:
    """A pretend provider for development and tests. Webhooks are signed with
    BILLING_SANDBOX_SECRET (HMAC-SHA256, header `X-Sandbox-Signature`) and carry the normalised
    event directly. Never available in production."""

    code = "sandbox"

    def __init__(self, settings: Settings) -> None:
        self._secret = settings.billing_sandbox_secret
        self._production = settings.environment is Environment.PRODUCTION

    def configured(self) -> bool:
        return self._secret is not None and not self._production

    def verify(self, headers: Mapping[str, str], body: bytes) -> None:
        if not self.configured() or self._secret is None:
            raise InvalidSignatureError
        expected = hmac_hex(self._secret.get_secret_value(), body)
        if not same(expected, header(headers, "x-sandbox-signature")):
            raise InvalidSignatureError

    def parse(self, payload: dict[str, Any]) -> NormalizedEvent:
        data = payload.get("data") or {}
        kind = str(payload.get("type", "ignored"))
        card = data.get("card")
        return NormalizedEvent(
            event_id=str(payload["id"]),
            kind=kind if kind in _KINDS else "ignored",  # type: ignore[arg-type]
            occurred_at=_when(data.get("occurredAt")),
            provider_payment_id=data.get("paymentId"),
            provider_subscription_id=data.get("subscriptionId"),
            business_id=_uuid(data.get("businessId")),
            plan_id=_uuid(data.get("planId")),
            interval=_interval(data.get("interval")),
            coupon_id=_uuid(data.get("couponId")),
            invoice_id=_uuid(data.get("invoiceId")),
            amount=_decimal(data.get("amount")),
            currency=data.get("currency"),
            period_end=_date(data.get("periodEnd")),
            refund_id=data.get("refundId"),
            refund_amount=_decimal(data.get("refundAmount")),
            failure_reason=data.get("failureReason"),
            cancel_immediately=bool(data.get("cancelImmediately")),
            payment_method=None
            if not card
            else {
                "ref": card.get("ref", "sandbox-card"),
                "brand": card.get("brand"),
                "last4": card.get("last4"),
                "exp_month": card.get("expMonth"),
                "exp_year": card.get("expYear"),
            },
        )

    def create_checkout(self, request: CheckoutRequest) -> str:
        return f"https://sandbox.invalid/checkout/{uuid.uuid4()}"

    def refund(self, provider_payment_id: str, amount: Decimal, full: bool, reason: str) -> str:
        return f"re_sandbox_{uuid.uuid4().hex[:12]}"

    def cancel(self, provider_subscription_id: str, immediately: bool) -> None:
        return None

    def change_plan(
        self, provider_subscription_id: str, plan: Plan, interval: BillingInterval
    ) -> None:
        return None

    def payment_method_url(self, provider_subscription_id: str) -> str:
        return "https://sandbox.invalid/payment-method"


_KINDS = {"payment_succeeded", "payment_failed", "payment_refunded", "subscription_canceled"}


class PaddleProvider:
    code = "paddle"

    def __init__(self, settings: Settings) -> None:
        self._key = settings.paddle_api_key
        self._secret = settings.paddle_webhook_secret
        self._base = (
            "https://api.paddle.com"
            if settings.paddle_environment == "live"
            else "https://sandbox-api.paddle.com"
        )

    def configured(self) -> bool:
        return self._key is not None and self._secret is not None

    def _token(self) -> str:
        if self._key is None:
            raise ProviderNotReadyError("Paddle isn't configured.")
        return self._key.get_secret_value()

    def verify(self, headers: Mapping[str, str], body: bytes) -> None:
        if self._secret is None:
            raise InvalidSignatureError
        parts = [
            p.split("=", 1) for p in header(headers, "paddle-signature").split(";") if "=" in p
        ]
        timestamp = next((v for k, v in parts if k == "ts"), "")
        signatures = [v for k, v in parts if k == "h1"]  # several while a secret is rotated
        if not timestamp.isdigit() or not signatures:
            raise InvalidSignatureError
        if abs(time.time() - int(timestamp)) > REPLAY_TOLERANCE_SECONDS:
            raise InvalidSignatureError  # too old: a replay
        expected = hmac_hex(self._secret.get_secret_value(), f"{timestamp}:".encode() + body)
        if not any(same(expected, s) for s in signatures):
            raise InvalidSignatureError

    @staticmethod
    def _amount(totals: object, currency: str | None) -> Decimal | None:
        """Paddle amounts are in the currency's smallest unit, as text."""
        raw = totals.get("total") if isinstance(totals, dict) else None
        value = _decimal(raw)
        if value is None:
            return None
        return value / (1 if currency in {"JPY", "KRW", "VND", "CLP", "HUF"} else 100)

    def parse(self, payload: dict[str, Any]) -> NormalizedEvent:
        kind_name = str(payload.get("event_type", ""))
        data = payload.get("data") or {}
        custom = data.get("custom_data") or {}
        base: dict[str, Any] = {
            "event_id": str(payload["event_id"]),
            "occurred_at": _when(payload.get("occurred_at")),
            "business_id": _uuid(custom.get("businessId")),
            "plan_id": _uuid(custom.get("planId")),
            "interval": _interval(custom.get("interval")),
            "coupon_id": _uuid(custom.get("couponId")),
            "invoice_id": _uuid(custom.get("invoiceId")),
        }
        if kind_name == "transaction.completed":
            currency = data.get("currency_code")
            attempt = (data.get("payments") or [{}])[0]
            card = (attempt.get("method_details") or {}).get("card") or {}
            return NormalizedEvent(
                **{
                    **base,
                    "occurred_at": _when(data.get("billed_at") or payload.get("occurred_at")),
                },
                kind="payment_succeeded",
                provider_payment_id=data.get("id"),
                provider_subscription_id=data.get("subscription_id"),
                amount=self._amount((data.get("details") or {}).get("totals"), currency),
                currency=currency,
                period_end=_date((data.get("billing_period") or {}).get("ends_at")),
                payment_method=None
                if not card
                else {
                    "ref": attempt.get("payment_method_id") or f"paddle-{card.get('last4')}",
                    "brand": card.get("type"),
                    "last4": card.get("last4"),
                    "exp_month": card.get("expiry_month"),
                    "exp_year": card.get("expiry_year"),
                },
            )
        if kind_name == "transaction.payment_failed":
            attempt = (data.get("payments") or [{}])[0]
            return NormalizedEvent(
                **base,
                kind="payment_failed",
                provider_payment_id=data.get("id"),
                provider_subscription_id=data.get("subscription_id"),
                amount=self._amount(
                    (data.get("details") or {}).get("totals"), data.get("currency_code")
                ),
                currency=data.get("currency_code"),
                failure_reason=str(attempt.get("error_code") or "payment failed")[:200],
            )
        if kind_name == "subscription.canceled":
            return NormalizedEvent(
                **base,
                kind="subscription_canceled",
                provider_subscription_id=data.get("id"),
                cancel_immediately=True,  # Paddle sends this when the cancellation takes effect
            )
        if kind_name in {"adjustment.created", "adjustment.updated"} and (
            data.get("action") == "refund" and data.get("status") == "approved"
        ):
            return NormalizedEvent(
                **base,
                kind="payment_refunded",
                provider_payment_id=data.get("transaction_id"),
                refund_id=data.get("id"),
                refund_amount=self._amount(data.get("totals"), data.get("currency_code")),
                currency=data.get("currency_code"),
            )
        return NormalizedEvent(**base, kind="ignored")

    def create_checkout(self, request: CheckoutRequest) -> str:
        price_id = (request.plan.provider_prices.get("paddle") or {}).get(request.interval.value)
        if not price_id:
            raise ProviderNotReadyError("This plan has no Paddle price yet (set it in Plans).")
        body: dict[str, Any] = {
            "items": [{"price_id": price_id, "quantity": 1}],
            "collection_mode": "automatic",
            "custom_data": {
                "businessId": str(request.business_id),
                "planId": str(request.plan.id),
                "interval": request.interval.value,
                **({"couponId": str(request.coupon_id)} if request.coupon_id else {}),
                **({"invoiceId": str(request.invoice_id)} if request.invoice_id else {}),
            },
        }
        if request.coupon_provider_id:
            body["discount_id"] = request.coupon_provider_id
        result = call_json("POST", f"{self._base}/transactions", token=self._token(), body=body)
        url = ((result.get("data") or {}).get("checkout") or {}).get("url")
        if not url:
            raise ProviderNotReadyError("Paddle didn't return a checkout link.")
        return str(url)

    def refund(self, provider_payment_id: str, amount: Decimal, full: bool, reason: str) -> str:
        if not full:
            raise ProviderNotReadyError(
                "Paddle partial refunds are made in the Paddle dashboard; record it here after."
            )
        result = call_json(
            "POST",
            f"{self._base}/adjustments",
            token=self._token(),
            body={
                "action": "refund",
                "type": "full",
                "transaction_id": provider_payment_id,
                "reason": reason[:200],
            },
        )
        return str((result.get("data") or {}).get("id", ""))

    def cancel(self, provider_subscription_id: str, immediately: bool) -> None:
        call_json(
            "POST",
            f"{self._base}/subscriptions/{provider_subscription_id}/cancel",
            token=self._token(),
            body={"effective_from": "immediately" if immediately else "next_billing_period"},
        )

    def change_plan(
        self, provider_subscription_id: str, plan: Plan, interval: BillingInterval
    ) -> None:
        price_id = (plan.provider_prices.get("paddle") or {}).get(interval.value)
        if not price_id:
            raise ProviderNotReadyError("This plan has no Paddle price yet (set it in Plans).")
        call_json(
            "PATCH",
            f"{self._base}/subscriptions/{provider_subscription_id}",
            token=self._token(),
            body={
                "items": [{"price_id": price_id, "quantity": 1}],
                "proration_billing_mode": "prorated_immediately",
            },
        )

    def payment_method_url(self, provider_subscription_id: str) -> str:
        result = call_json(
            "GET", f"{self._base}/subscriptions/{provider_subscription_id}", token=self._token()
        )
        url = (((result.get("data") or {}).get("management_urls")) or {}).get(
            "update_payment_method"
        )
        if not url:
            raise ProviderNotReadyError("Paddle didn't return a payment-method link.")
        return str(url)


def build_providers(settings: Settings) -> dict[str, Any]:
    from app.modules.billing.providers.polar import PolarProvider  # polar.py imports this module

    return {
        p.code: p
        for p in (SandboxProvider(settings), PaddleProvider(settings), PolarProvider(settings))
    }


__all__ = [
    "PaddleProvider",
    "SandboxProvider",
    "build_providers",
    "json",
]
