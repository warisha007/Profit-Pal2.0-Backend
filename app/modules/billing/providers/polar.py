"""Polar (polar.sh): hosted checkout, subscriptions and the customer portal.

Polar signs webhooks with the Standard Webhooks scheme (`webhook-id`, `webhook-timestamp`,
`webhook-signature: v1,<base64 HMAC-SHA256 of "id.timestamp.body">`). The signing key is the
endpoint secret's own text. The API and the event shapes follow Polar's documentation, but this
adapter has NOT been run against Polar's sandbox: do that with a sandbox token before switching
online payments on (see BILLING.md).

Prices live in Polar: each plan stores the Polar *product id* (Admin -> Plans), so the amount the
customer pays is the product's price in Polar.
"""

import base64
import hashlib
import hmac
import time
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from app.core.config import Settings
from app.modules.billing.providers.adapters import (
    REPLAY_TOLERANCE_SECONDS,
    _date,
    _decimal,
    _interval,
    _uuid,
    _when,
)
from app.modules.billing.providers.base import (
    CheckoutRequest,
    InvalidSignatureError,
    NormalizedEvent,
    ProviderNotReadyError,
    call_json,
    header,
    same,
)
from app.modules.platform.models import BillingInterval, Plan

ZERO_DECIMAL = {"JPY", "KRW", "VND", "CLP", "HUF"}


class PolarProvider:
    code = "polar"

    def __init__(self, settings: Settings) -> None:
        self._token_value = settings.polar_access_token
        self._secret = settings.polar_webhook_secret
        self._base = (
            "https://api.polar.sh/v1"
            if settings.polar_environment == "production"
            else "https://sandbox-api.polar.sh/v1"
        )

    def configured(self) -> bool:
        return self._token_value is not None and self._secret is not None

    def _token(self) -> str:
        if self._token_value is None:
            raise ProviderNotReadyError("Polar isn't configured.")
        return self._token_value.get_secret_value()

    def verify(self, headers: Mapping[str, str], body: bytes) -> None:
        if self._secret is None:
            raise InvalidSignatureError
        message_id = header(headers, "webhook-id")
        timestamp = header(headers, "webhook-timestamp")
        signatures = header(headers, "webhook-signature").split()  # "v1,abc v1,def" while rotating
        if not message_id or not timestamp.isdigit() or not signatures:
            raise InvalidSignatureError
        if abs(time.time() - int(timestamp)) > REPLAY_TOLERANCE_SECONDS:
            raise InvalidSignatureError  # too old: a replay
        signed = f"{message_id}.{timestamp}.".encode() + body
        digest = hmac.new(self._secret.get_secret_value().encode(), signed, hashlib.sha256).digest()
        expected = base64.b64encode(digest).decode()
        candidates = [s.split(",", 1)[1] for s in signatures if s.startswith("v1,")]
        if not any(same(expected, c) for c in candidates):
            raise InvalidSignatureError

    @staticmethod
    def _amount(raw: object, currency: str | None) -> Decimal | None:
        """Polar amounts are in the currency's smallest unit (cents)."""
        value = _decimal(raw)
        if value is None:
            return None
        return value / (1 if (currency or "").upper() in ZERO_DECIMAL else 100)

    def parse(self, payload: dict[str, Any]) -> NormalizedEvent:
        kind_name = str(payload.get("type", ""))
        data = payload.get("data") or {}
        meta = data.get("metadata") or {}
        stamp = data.get("modified_at") or data.get("created_at") or payload.get("timestamp")
        base: dict[str, Any] = {
            "event_id": f"{kind_name}:{data.get('id')}:{stamp}",
            "occurred_at": _when(stamp),
            "business_id": _uuid(meta.get("businessId")),
            "plan_id": _uuid(meta.get("planId")),
            "interval": _interval(meta.get("interval")),
            "coupon_id": _uuid(meta.get("couponId")),
            "invoice_id": _uuid(meta.get("invoiceId")),
        }
        currency = (data.get("currency") or "").upper() or None
        if kind_name == "order.paid":
            subscription = data.get("subscription") or {}
            return NormalizedEvent(
                **base,
                kind="payment_succeeded",
                provider_payment_id=data.get("id"),
                provider_subscription_id=data.get("subscription_id"),
                amount=self._amount(data.get("total_amount", data.get("amount")), currency),
                currency=currency,
                period_end=_date(subscription.get("current_period_end")),
            )
        if kind_name == "order.refunded":
            refunded = self._amount(data.get("refunded_amount"), currency)
            return NormalizedEvent(
                **base,
                kind="payment_refunded",
                provider_payment_id=data.get("id"),
                refund_id=f"{data.get('id')}:{data.get('refunded_amount')}",
                refund_amount=refunded,
                currency=currency,
            )
        if kind_name == "subscription.past_due":
            return NormalizedEvent(
                **base,
                kind="payment_failed",
                provider_subscription_id=data.get("id"),
                failure_reason="payment failed",
            )
        if kind_name in {"subscription.canceled", "subscription.revoked"}:
            return NormalizedEvent(
                **base,
                kind="subscription_canceled",
                provider_subscription_id=data.get("id"),
                # `canceled`: ends at the period's end; `revoked`: access ended now.
                cancel_immediately=kind_name == "subscription.revoked",
            )
        return NormalizedEvent(**base, kind="ignored")

    @staticmethod
    def _product_id(plan: Plan, interval: BillingInterval) -> str:
        prices = plan.provider_prices.get("polar") or {}
        product = prices.get(interval.value) or prices.get("monthly")
        if not product:
            raise ProviderNotReadyError("This plan has no Polar product id yet (set it in Plans).")
        return str(product)

    def create_checkout(self, request: CheckoutRequest) -> str:
        body: dict[str, Any] = {
            "products": [self._product_id(request.plan, request.interval)],
            "customer_email": request.email,
            "external_customer_id": str(request.business_id),
            "success_url": request.return_url,
            "metadata": {
                "businessId": str(request.business_id),
                "planId": str(request.plan.id),
                "interval": request.interval.value,
                **({"couponId": str(request.coupon_id)} if request.coupon_id else {}),
                **({"invoiceId": str(request.invoice_id)} if request.invoice_id else {}),
            },
        }
        if request.coupon_provider_id:
            body["discount_id"] = request.coupon_provider_id
        result = call_json("POST", f"{self._base}/checkouts/", token=self._token(), body=body)
        url = result.get("url")
        if not url:
            raise ProviderNotReadyError("Polar didn't return a checkout link.")
        return str(url)

    def refund(self, provider_payment_id: str, amount: Decimal, full: bool, reason: str) -> str:
        result = call_json(
            "POST",
            f"{self._base}/refunds/",
            token=self._token(),
            body={
                "order_id": provider_payment_id,
                "reason": "customer_request",
                "amount": int((amount * 100).to_integral_value()),
                "comment": reason[:200],
            },
        )
        return str(result.get("id", ""))

    def cancel(self, provider_subscription_id: str, immediately: bool) -> None:
        url = f"{self._base}/subscriptions/{provider_subscription_id}"
        if immediately:
            call_json("DELETE", url, token=self._token())
        else:
            call_json("PATCH", url, token=self._token(), body={"cancel_at_period_end": True})

    def change_plan(
        self, provider_subscription_id: str, plan: Plan, interval: BillingInterval
    ) -> None:
        call_json(
            "PATCH",
            f"{self._base}/subscriptions/{provider_subscription_id}",
            token=self._token(),
            body={"product_id": self._product_id(plan, interval)},
        )

    def payment_method_url(self, provider_subscription_id: str) -> str:
        """Polar's customer portal, where the customer updates their card and sees invoices."""
        subscription = call_json(
            "GET", f"{self._base}/subscriptions/{provider_subscription_id}", token=self._token()
        )
        customer_id = subscription.get("customer_id")
        if not customer_id:
            raise ProviderNotReadyError("Polar didn't return the customer.")
        session = call_json(
            "POST",
            f"{self._base}/customer-sessions/",
            token=self._token(),
            body={"customer_id": customer_id},
        )
        url = session.get("customer_portal_url")
        if not url:
            raise ProviderNotReadyError("Polar didn't return a customer portal link.")
        return str(url)
