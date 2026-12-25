"""What every payment provider must offer, so the rest of ProfitPal never depends on one.

A provider turns a customer into a checkout link, tells us (by webhook) what happened, and can
refund or cancel. Everything it tells us is normalised into a `NormalizedEvent`.
"""

import hashlib
import hmac
import json
import urllib.error
import urllib.request
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, Protocol

from app.modules.platform.models import BillingInterval, Plan

EventKind = Literal[
    "payment_succeeded", "payment_failed", "payment_refunded", "subscription_canceled", "ignored"
]


class InvalidSignatureError(Exception):
    """The webhook wasn't signed by the provider (or was replayed)."""


class ProviderNotReadyError(Exception):
    """The provider isn't configured, or this call isn't available for it yet."""


class ProviderError(Exception):
    """The provider's API refused or failed."""


@dataclass(frozen=True)
class NormalizedEvent:
    event_id: str
    kind: EventKind
    occurred_at: datetime
    provider_payment_id: str | None = None
    provider_subscription_id: str | None = None
    business_id: uuid.UUID | None = None
    plan_id: uuid.UUID | None = None
    interval: BillingInterval | None = None
    coupon_id: uuid.UUID | None = None
    invoice_id: uuid.UUID | None = None
    amount: Decimal | None = None
    currency: str | None = None
    period_end: date | None = None
    refund_id: str | None = None
    refund_amount: Decimal | None = None
    failure_reason: str | None = None
    cancel_immediately: bool = False
    # What the provider reports about the card: brand, last4, exp_month, exp_year, ref. Never a
    # card number.
    payment_method: dict[str, Any] | None = None


@dataclass(frozen=True)
class CheckoutRequest:
    business_id: uuid.UUID
    plan: Plan
    interval: BillingInterval
    email: str
    amount: Decimal  # what the customer should pay, after any coupon
    return_url: str
    coupon_id: uuid.UUID | None = None
    coupon_provider_id: str | None = None
    invoice_id: uuid.UUID | None = None


class BillingProvider(Protocol):
    code: str

    def configured(self) -> bool: ...

    def verify(self, headers: Mapping[str, str], body: bytes) -> None:
        """Raises InvalidSignatureError unless the body was signed by the provider."""

    def parse(self, payload: dict[str, Any]) -> NormalizedEvent: ...

    def create_checkout(self, request: CheckoutRequest) -> str:
        """A link to the provider's own checkout page. Card details are entered there."""

    def refund(self, provider_payment_id: str, amount: Decimal, full: bool, reason: str) -> str: ...

    def cancel(self, provider_subscription_id: str, immediately: bool) -> None: ...

    def change_plan(
        self, provider_subscription_id: str, plan: Plan, interval: BillingInterval
    ) -> None: ...

    def payment_method_url(self, provider_subscription_id: str) -> str: ...


# --- Helpers shared by the adapters ---------------------------------------------------------------


def hmac_hex(secret: str, body: bytes, algorithm: str = "sha256") -> str:
    return hmac.new(secret.encode(), body, getattr(hashlib, algorithm)).hexdigest()


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def header(headers: Mapping[str, str], name: str) -> str:
    """A header value, whatever its capitalisation ('' when missing)."""
    wanted = name.lower()
    return next((v for k, v in headers.items() if k.lower() == wanted), "")


def call_json(
    method: str, url: str, *, token: str, body: dict[str, Any] | None = None, timeout: float = 15
) -> dict[str, Any]:
    """One JSON call to a provider's API. The key goes in a header, never in a URL or a log."""
    request = urllib.request.Request(  # noqa: S310 - https URLs set by the adapters
        url,
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            data: dict[str, Any] = json.loads(response.read() or b"{}")
            return data
    except urllib.error.HTTPError as exc:
        raise ProviderError(f"The payment provider refused the request ({exc.code}).") from None
    except urllib.error.URLError, TimeoutError, ValueError:
        raise ProviderError("The payment provider couldn't be reached.") from None
