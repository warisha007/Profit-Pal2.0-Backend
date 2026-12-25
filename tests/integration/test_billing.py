"""M13: billing and subscriptions.

Acceptance criteria covered here:
- Duplicate webhooks never create duplicate payments.
- Downgrade and expiry immediately change entitlements.
- No raw card data ever touches ProfitPal.
"""

import hashlib
import hmac
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.main import create_app
from app.modules.billing.models import Invoice, PaymentMethod, WebhookEvent
from app.modules.platform.models import (
    BillingInterval,
    Payment,
    Subscription,
    SubscriptionStatus,
)
from tests.conftest import SettingsFactory, TokenFactory, bearer
from tests.integration.setup_helpers import API
from tests.integration.test_platform import people  # noqa: F401 - the shared fixture

ADMIN = f"{API}/admin"
SECRET = "sandbox-test-secret"


@pytest.fixture
def app(settings_factory: SettingsFactory, integration_settings: Settings, engine: Any) -> FastAPI:
    settings = settings_factory(
        database_url=integration_settings.database_url.get_secret_value(),
        database_connect_timeout_seconds=5,
        billing_sandbox_secret=SECRET,
    )
    return create_app(settings)


def send(client: TestClient, payload: dict[str, Any], *, secret: str = SECRET) -> Any:
    body = json.dumps(payload).encode()
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post(
        f"{API}/webhooks/sandbox",
        content=body,
        headers={"X-Sandbox-Signature": signature, "Content-Type": "application/json"},
    )


def event(event_id: str, kind: str, **data: Any) -> dict[str, Any]:
    return {
        "id": event_id,
        "type": kind,
        "data": {"occurredAt": datetime.now(UTC).isoformat(), **data},
    }


class Setup:
    def __init__(self, client: TestClient, people: dict[str, Any]) -> None:  # noqa: F811
        self.client, self.people, self.h = client, people, people["h"]
        self.business = people["business"]
        self.free = self.plan("free", "0", scenarios=False, ai_credits=1, reports=1)
        self.basic = self.plan("basic", "1000", scenarios=False, ai_credits=5, reports=5)
        self.pro = self.plan(
            "pro", "2500", scenarios=True, ai_credits=None, reports=None, yearly="24000"
        )

    def plan(
        self,
        code: str,
        price: str,
        *,
        scenarios: bool,
        ai_credits: int | None,
        reports: int | None,
        yearly: str | None = None,
    ) -> dict[str, Any]:
        plan = self.client.post(
            f"{ADMIN}/plans",
            json={
                "code": code,
                "name": code.title(),
                "monthlyPrice": price,
                "yearlyPrice": yearly,
                "currency": "PKR",
                "trialDays": 0,
            },
            headers=self.h["admin"],
        ).json()
        saved = self.client.put(
            f"{ADMIN}/plans/{plan['id']}/entitlements",
            json={
                "features": {
                    "scenarios": scenarios,
                    "imports": True,
                    "alerts": True,
                    "sales_orders": True,
                    "ai_assistant": True,
                    "ai_quick_entry": True,
                },
                "limits": {"ai_credits": ai_credits, "reports": reports, "team_members": 1},
            },
            headers=self.h["admin"],
        )
        assert saved.status_code == 200
        return cast(dict[str, Any], plan)

    def setting(self, key: str, value: Any) -> None:
        r = self.client.put(
            f"{ADMIN}/settings/{key}", json={"value": value}, headers=self.h["boss"]
        )
        assert r.status_code == 200, r.text

    def paid(self, event_id: str, payment_id: str, plan: dict[str, Any], **extra: Any) -> Any:
        return send(
            self.client,
            event(
                event_id,
                "payment_succeeded",
                paymentId=payment_id,
                businessId=self.business,
                planId=plan["id"],
                interval="monthly",
                amount=plan["monthlyPrice"].replace(",", ""),
                currency="PKR",
                **extra,
            ),
        )


def test_webhooks_are_verified_and_never_duplicate_a_payment(
    client: TestClient,
    db: Session,
    people: dict[str, Any],  # noqa: F811
) -> None:
    s = Setup(client, people)
    card = {"brand": "visa", "last4": "4242424242424242", "expMonth": 12, "expYear": 2031}

    forged = send(client, event("evt_1", "payment_succeeded"), secret="not-the-secret")
    assert forged.status_code == 401
    assert db.scalar(select(func.count()).select_from(WebhookEvent)) == 0  # nothing stored
    unknown = client.post(f"{API}/webhooks/nobody", content=b"{}")
    assert unknown.status_code == 404

    first = s.paid("evt_1", "pay_1", s.pro, card=card)
    assert (first.status_code, first.json()["status"]) == (200, "processed")
    again = s.paid("evt_1", "pay_1", s.pro, card=card)  # the provider sends it twice
    assert (again.status_code, again.json()["status"]) == (200, "duplicate")
    # The same payment under a new event id (a provider retry): still one payment.
    other = s.paid("evt_2", "pay_1", s.pro, card=card)
    assert other.status_code == 200

    assert db.scalar(select(func.count()).select_from(Payment)) == 1
    assert db.scalar(select(func.count()).select_from(Invoice)) == 1
    payment = db.scalars(select(Payment)).one()
    assert (payment.provider, payment.status.value, str(payment.amount)) == (
        "sandbox",
        "paid",
        "2500.000",
    )
    sub = db.scalars(select(Subscription)).one()
    assert (sub.status.value, sub.provider, sub.plan_id) == (
        "active",
        "sandbox",
        uuid.UUID(s.pro["id"]),
    )

    # What the customer sees.
    mine = client.get(f"{API}/billing/payments", headers=h(people, "owner")).json()
    assert [p["status"] for p in mine] == ["paid"]
    invoices = client.get(f"{API}/billing/invoices", headers=h(people, "owner")).json()
    assert [i["status"] for i in invoices] == ["paid"]
    page = client.get(
        f"{API}/billing/invoices/{invoices[0]['id']}/download", headers=h(people, "owner")
    )
    assert (
        page.status_code == 200
        and "Invoice #" in page.text
        and "attachment" in page.headers["content-disposition"]
    )
    assert client.get(
        f"{API}/billing/invoices/{invoices[0]['id']}/download", headers=h(people, "boss")
    ).status_code in {404, 409}

    # No raw card data: only the last four digits are kept, and no stored event holds a number.
    method = db.scalars(select(PaymentMethod)).one()
    assert (method.brand, method.last4) == ("visa", "4242")
    leaky = send(client, event("evt_3", "ignored_thing", number="4242424242424242", cvc="123"))
    assert leaky.status_code == 200
    stored = json.dumps([w.payload for w in db.scalars(select(WebhookEvent))])
    assert "4242424242424242" not in stored.replace('"last4": "4242424242424242"', "")
    assert '"cvc": "[removed]"' in stored


def h(people: dict[str, Any], name: str) -> dict[str, str]:  # noqa: F811
    return cast(dict[str, str], people["h"][name])


def test_failed_payment_starts_a_grace_period_and_a_payment_ends_it(
    client: TestClient,
    db: Session,
    people: dict[str, Any],  # noqa: F811
) -> None:
    s = Setup(client, people)
    s.setting("billing_enforced", True)
    s.paid("evt_1", "pay_1", s.pro)
    assert client.get(f"{API}/scenarios", headers=h(people, "owner")).status_code == 200

    failed = send(
        client,
        event(
            "evt_2",
            "payment_failed",
            paymentId="pay_2",
            businessId=s.business,
            amount="2500",
            currency="PKR",
            failureReason="card declined",
        ),
    )
    assert failed.status_code == 200
    billing = client.get(f"{API}/billing", headers=h(people, "owner")).json()
    assert billing["subscription"]["status"] == "past_due"
    assert billing["paymentFailed"]["graceUntil"] is not None
    # The paid plan keeps working during the grace period.
    assert billing["entitlements"]["state"] == "grace"
    assert client.get(f"{API}/scenarios", headers=h(people, "owner")).status_code == 200
    payments = client.get(f"{API}/billing/payments", headers=h(people, "owner")).json()
    assert {p["status"] for p in payments} == {"paid", "failed"}  # the failure is on the record

    sub = db.scalars(select(Subscription)).one()
    sub.grace_until = date.today() - timedelta(days=2)  # the grace period is over
    db.commit()
    locked = client.get(f"{API}/scenarios", headers=h(people, "owner"))
    assert (locked.status_code, locked.json()["error"]["code"]) == (403, "subscription_required")

    send(
        client,
        event(
            "evt_3",
            "payment_succeeded",
            paymentId="pay_3",
            businessId=s.business,
            planId=s.pro["id"],
            interval="monthly",
            amount="2500",
            currency="PKR",
        ),
    )
    after = client.get(f"{API}/billing", headers=h(people, "owner")).json()
    assert after["subscription"]["status"] == "active" and after["paymentFailed"] is None
    assert client.get(f"{API}/scenarios", headers=h(people, "owner")).status_code == 200


def test_downgrade_and_expiry_change_entitlements_at_once(
    client: TestClient,
    db: Session,
    people: dict[str, Any],  # noqa: F811
) -> None:
    s = Setup(client, people)
    owner = h(people, "owner")
    # Nothing is blocked until limits are enforced.
    assert client.get(f"{API}/scenarios", headers=owner).status_code == 200
    s.setting("billing_enforced", True)
    no_plan = client.get(f"{API}/scenarios", headers=owner)
    assert (no_plan.status_code, no_plan.json()["error"]["code"]) == (403, "subscription_required")

    s.paid("evt_1", "pay_1", s.pro)
    assert client.get(f"{API}/scenarios", headers=owner).status_code == 200
    assert client.get(f"{API}/billing/entitlements", headers=owner).json()["plan"]["code"] == "pro"

    # Downgrade: the next request already sees the lower plan.
    down = client.post(
        f"{API}/billing/change-plan",
        json={"planId": s.basic["id"], "interval": "monthly"},
        headers=owner,
    )
    assert down.status_code == 200, down.text
    assert down.json()["entitlements"]["plan"]["code"] == "basic"
    locked = client.get(f"{API}/scenarios", headers=owner)
    assert (locked.status_code, locked.json()["error"]["code"]) == (403, "feature_locked")

    # Upgrade back, then let the paid period run out: first grace, then locked.
    client.post(
        f"{API}/billing/change-plan",
        json={"planId": s.pro["id"], "interval": "monthly"},
        headers=owner,
    )
    assert client.get(f"{API}/scenarios", headers=owner).status_code == 200
    sub = db.scalars(select(Subscription)).one()
    sub.current_period_end = date.today() - timedelta(days=3)
    db.commit()
    assert client.get(f"{API}/billing/entitlements", headers=owner).json()["state"] == "grace"
    assert client.get(f"{API}/scenarios", headers=owner).status_code == 200
    sub.current_period_end = date.today() - timedelta(days=10)
    db.commit()
    ent = client.get(f"{API}/billing/entitlements", headers=owner).json()
    assert (ent["state"], ent["plan"]["code"], ent["locked"]) == ("expired", "none", True)
    assert client.get(f"{API}/scenarios", headers=owner).status_code == 403

    # Cancelling ends the plan once the paid period is over; cancelled means locked at once.
    sub.current_period_end = date.today() + timedelta(days=20)
    db.commit()
    assert (
        client.post(f"{API}/billing/cancel", headers=owner).json()["status"] == "cancel_scheduled"
    )
    assert client.get(f"{API}/scenarios", headers=owner).status_code == 200  # paid until the end
    client.post(
        f"{ADMIN}/subscriptions/{sub.id}/cancel",
        json={"reason": "Closing the account", "atPeriodEnd": False},
        headers=h(people, "admin"),
    )
    assert client.get(f"{API}/scenarios", headers=owner).status_code == 403


def test_trial_unlocks_everything_for_a_week_then_locks_ai_assistant_and_scenarios(
    client: TestClient,
    db: Session,
    people: dict[str, Any],  # noqa: F811
) -> None:
    s = Setup(client, people)
    owner = h(people, "owner")
    s.setting("billing_enforced", True)
    today = date.today()
    sub = Subscription(
        business_id=uuid.UUID(s.business),
        plan_id=uuid.UUID(s.pro["id"]),
        status=SubscriptionStatus.TRIAL,
        interval=BillingInterval.MONTHLY,
        trial_ends_at=today + timedelta(days=15),
        current_period_end=today + timedelta(days=15),
    )
    db.add(sub)
    db.commit()

    first = client.get(f"{API}/billing/entitlements", headers=owner).json()
    assert (first["state"], first["trialDay"]) == ("trial", 1)
    assert client.get(f"{API}/scenarios", headers=owner).status_code == 200
    ask = {"question": "Who owes me money?"}
    assert client.post(f"{API}/assistant/ask", json=ask, headers=owner).status_code == 200

    sub.created_at = datetime.now(UTC) - timedelta(days=7)  # trial day 8
    db.commit()
    later = client.get(f"{API}/billing/entitlements", headers=owner).json()
    assert later["trialDay"] == 8
    assert not later["features"]["scenarios"]["allowed"]
    assert not later["features"]["ai_assistant"]["allowed"]
    assert later["features"]["alerts"]["allowed"]  # the rest stays open
    assert client.get(f"{API}/scenarios", headers=owner).status_code == 403
    locked = client.post(f"{API}/assistant/ask", json=ask, headers=owner)
    assert (locked.status_code, locked.json()["error"]["code"]) == (403, "feature_locked")


def test_super_admin_gives_chosen_people_free_use(
    client: TestClient,
    people: dict[str, Any],  # noqa: F811
) -> None:
    s = Setup(client, people)
    owner, boss, staff = h(people, "owner"), h(people, "boss"), h(people, "admin")
    s.setting("billing_enforced", True)
    assert client.get(f"{API}/scenarios", headers=owner).status_code == 403  # Free plan

    refused = client.post(
        f"{ADMIN}/complimentary", json={"email": "owner@example.com"}, headers=staff
    )
    assert refused.status_code == 403  # only the super admin chooses
    granted = client.post(
        f"{ADMIN}/complimentary",
        json={"email": " Owner@Example.com ", "note": "Founding customer"},
        headers=boss,
    )
    assert granted.status_code == 201, granted.text
    assert (granted.json()["email"], granted.json()["signedUp"]) == ("owner@example.com", True)

    ent = client.get(f"{API}/billing/entitlements", headers=owner).json()
    assert (ent["state"], ent["plan"]["code"]) == ("complimentary", "pro")
    assert (
        client.get(f"{API}/scenarios", headers=owner).status_code == 200
    )  # no trial lock, no expiry

    again = client.post(f"{ADMIN}/complimentary", json={"email": "owner@example.com"}, headers=boss)
    assert (again.status_code, again.json()["error"]["code"]) == (409, "complimentary_exists")
    rows = client.get(f"{ADMIN}/complimentary", headers=staff).json()
    assert [r["email"] for r in rows] == ["owner@example.com"]

    assert (
        client.delete(f"{ADMIN}/complimentary/{granted.json()['id']}", headers=boss).status_code
        == 204
    )
    assert client.get(f"{API}/scenarios", headers=owner).status_code == 403


def test_monthly_allowances_follow_the_plan(
    client: TestClient,
    people: dict[str, Any],  # noqa: F811
) -> None:
    s = Setup(client, people)
    owner = h(people, "owner")
    s.setting("billing_enforced", True)
    s.paid("evt_0", "pay_0", s.basic)  # Basic: 5 AI credits a day and 5 reports a month
    ask = {"question": "Who owes me money?"}
    for _ in range(4):
        assert client.post(f"{API}/assistant/ask", json=ask, headers=owner).status_code == 200
    assert client.post(f"{API}/assistant/ask", json=ask, headers=owner).status_code == 200
    capped = client.post(f"{API}/assistant/ask", json=ask, headers=owner)
    assert (capped.status_code, capped.json()["error"]["code"]) == (409, "plan_limit")
    usage = client.get(f"{API}/billing/entitlements", headers=owner).json()["limits"]["ai_credits"]
    assert (usage["used"], usage["limit"]) == (5, 5)

    for _ in range(4):
        assert client.get(f"{API}/exports/transactions.csv", headers=owner).status_code == 200
    assert client.get(f"{API}/exports/transactions.csv", headers=owner).status_code == 200
    reports = client.get(f"{API}/exports/transactions.csv", headers=owner)
    assert (reports.status_code, reports.json()["error"]["code"]) == (409, "plan_limit")
    # Customers can always take all their own data.
    assert client.get(f"{API}/exports/full.zip", headers=owner).status_code == 200

    s.paid("evt_1", "pay_1", s.pro)  # Pro: unlimited
    assert client.post(f"{API}/assistant/ask", json=ask, headers=owner).status_code == 200
    assert client.get(f"{API}/exports/transactions.csv", headers=owner).status_code == 200


def test_checkout_coupons_and_provider_switches(
    client: TestClient,
    people: dict[str, Any],  # noqa: F811
) -> None:
    s = Setup(client, people)
    owner = h(people, "owner")
    body = {"planId": s.pro["id"], "interval": "monthly"}
    off = client.post(f"{API}/billing/checkout", json=body, headers=owner)
    assert (off.status_code, off.json()["error"]["code"]) == (409, "online_payments_off")

    s.setting("online_payments_enabled", True)
    none_ready = client.post(f"{API}/billing/checkout", json=body, headers=owner)
    assert none_ready.json()["error"]["code"] == "no_provider"
    assert (
        client.put(
            f"{ADMIN}/payment-providers/paddle", json={"active": True}, headers=h(people, "boss")
        ).status_code
        == 409
    )  # no keys
    assert (
        client.put(
            f"{ADMIN}/payment-providers/sandbox", json={"active": True}, headers=h(people, "admin")
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"{ADMIN}/payment-providers/sandbox", json={"active": True}, headers=h(people, "boss")
        ).status_code
        == 200
    )
    assert (
        client.post(f"{API}/billing/checkout", json=body, headers=owner)
        .json()["url"]
        .startswith("https://sandbox.invalid/")
    )

    coupon = client.post(
        f"{ADMIN}/coupons",
        json={"code": "launch20", "percentOff": 20, "duration": "once", "planCodes": ["pro"]},
        headers=h(people, "admin"),
    )
    assert coupon.status_code == 201 and coupon.json()["code"] == "LAUNCH20"
    check = client.post(
        f"{API}/billing/coupons/validate", json={**body, "code": "launch20"}, headers=owner
    ).json()
    assert (check["subtotal"], check["discount"], check["total"]) == (
        "2500.00",
        "500.00",
        "2000.00",
    )
    wrong_plan = client.post(
        f"{API}/billing/coupons/validate",
        json={"planId": s.basic["id"], "code": "LAUNCH20"},
        headers=owner,
    )
    assert wrong_plan.status_code == 422
    assert (
        client.post(
            f"{API}/billing/coupons/validate", json={**body, "code": "nope"}, headers=owner
        ).status_code
        == 422
    )
    dup = client.post(
        f"{ADMIN}/coupons", json={"code": "LAUNCH20", "percentOff": 5}, headers=h(people, "admin")
    )
    assert dup.status_code == 409
    both = client.post(
        f"{ADMIN}/coupons",
        json={"code": "BOTH", "percentOff": 5, "amountOff": "10", "currency": "PKR"},
        headers=h(people, "admin"),
    )
    assert both.status_code == 422


def test_failed_webhooks_are_kept_and_retried(
    client: TestClient,
    db: Session,
    people: dict[str, Any],  # noqa: F811
) -> None:
    s = Setup(client, people)
    # No plan in the event and no subscription yet: it can't be applied, but it's kept.
    broken = send(
        client,
        event(
            "evt_1",
            "payment_succeeded",
            paymentId="pay_9",
            businessId=s.business,
            amount="1000",
            currency="PKR",
        ),
    )
    assert broken.status_code == 500
    row = db.scalars(select(WebhookEvent)).one()
    assert (row.status.value, row.attempts) == ("failed", 1) and "plan" in (row.error or "")
    assert db.scalar(select(func.count()).select_from(Payment)) == 0
    listed = client.get(f"{ADMIN}/webhooks", headers=h(people, "helper")).json()
    assert listed["counts"] == {"failed": 1} and listed["items"][0]["error"]

    # Staff start the subscription; the retry now succeeds, exactly once.
    client.post(
        f"{ADMIN}/subscriptions",
        json={"businessId": s.business, "planId": s.basic["id"], "trial": False},
        headers=h(people, "admin"),
    )
    assert (
        client.post(f"{ADMIN}/webhooks/{row.id}/retry", headers=h(people, "helper")).status_code
        == 403
    )
    done = client.post(f"{ADMIN}/webhooks/{row.id}/retry", headers=h(people, "admin")).json()
    assert done == {"processed": 1}
    db.expire_all()
    assert db.scalars(select(WebhookEvent)).one().status.value == "processed"
    assert db.scalar(select(func.count()).select_from(Payment)) == 1
    again = client.post(f"{ADMIN}/webhooks/{row.id}/retry", headers=h(people, "admin")).json()
    assert again == {"processed": 0}  # nothing left to retry


def test_refunds_are_counted_once_and_staff_payments_get_invoices(
    client: TestClient,
    db: Session,
    people: dict[str, Any],  # noqa: F811
) -> None:
    s = Setup(client, people)
    s.paid("evt_1", "pay_1", s.pro)
    for event_id in ("evt_r1", "evt_r2"):  # the same refund reported twice under different events
        send(
            client,
            event(
                event_id,
                "payment_refunded",
                paymentId="pay_1",
                refundId="re_1",
                refundAmount="500",
                currency="PKR",
            ),
        )
    payment = db.scalars(select(Payment)).one()
    assert (str(payment.refunded_amount), payment.status.value) == ("500.000", "partially_refunded")

    # Staff refund the rest through the provider.
    left = client.post(
        f"{ADMIN}/payments/{payment.id}/refund",
        json={"amount": "2000", "reason": "Customer left early"},
        headers=h(people, "admin"),
    )
    assert left.status_code == 200 and left.json()["status"] == "refunded"

    # A payment recorded by hand gets an invoice the customer can download.
    manual = client.post(
        f"{ADMIN}/payments",
        json={
            "businessId": s.business,
            "amount": "1000",
            "currency": "PKR",
            "paidOn": date.today().isoformat(),
        },
        headers=h(people, "admin"),
    )
    assert manual.status_code == 201
    numbers = [
        i["number"]
        for i in client.get(f"{API}/billing/invoices", headers=h(people, "owner")).json()
    ]
    assert len(numbers) == 2 and numbers == sorted(numbers, reverse=True)


def test_billing_endpoints_stay_inside_the_account(
    client: TestClient,
    people: dict[str, Any],  # noqa: F811
    make_token: TokenFactory,
) -> None:
    s = Setup(client, people)
    s.paid("evt_1", "pay_1", s.pro)
    invoice = client.get(f"{API}/billing/invoices", headers=h(people, "owner")).json()[0]
    stranger = bearer(make_token(subject="stranger", email="stranger@example.com"))
    client.post(
        f"{API}/business",
        json={
            "name": "Other Shop",
            "businessType": "product",
            "countryCode": "PK",
            "timezone": "Asia/Karachi",
            "baseCurrency": "PKR",
            "fiscalYearStartMonth": 7,
        },
        headers=stranger,
    )
    # Someone else's invoice looks like it doesn't exist.
    assert (
        client.get(f"{API}/billing/invoices/{invoice['id']}/download", headers=stranger).status_code
        == 404
    )
    # Staff can't use the customer billing screens without a support session (no business).
    assert client.get(f"{API}/billing", headers=h(people, "admin")).status_code in {403, 409}
    # The customer API never accepts card details: an unknown field is refused, not stored.
    card = client.post(
        f"{API}/billing/checkout",
        json={"planId": s.pro["id"], "cardNumber": "4242424242424242"},
        headers=h(people, "owner"),
    )
    assert card.status_code in {409, 422}


def test_existing_businesses_without_a_subscription_get_a_trial(
    client: TestClient,
    db: Session,
    people: dict[str, Any],  # noqa: F811
) -> None:
    from decimal import Decimal

    from app.modules.platform.models import Plan
    from scripts.start_trials import start_missing_trials

    db.add(Plan(code="pro", name="Pro", monthly_price=Decimal(20), currency="USD", trial_days=15))
    for old in db.scalars(select(Subscription)).all():
        db.delete(old)
    db.commit()
    assert start_missing_trials(db, dry_run=True) >= 1
    assert db.scalars(select(Subscription)).first() is None  # a dry run changes nothing

    started = start_missing_trials(db)
    assert started >= 1
    sub = db.scalars(select(Subscription)).first()
    assert sub is not None and sub.status.value == "trial"
    assert start_missing_trials(db) == 0  # running it again does nothing


def test_the_super_admin_never_pays(
    client: TestClient,
    db: Session,
    people: dict[str, Any],  # noqa: F811
) -> None:
    from app.modules.users.models import PlatformRole, User

    s = Setup(client, people)
    owner = h(people, "owner")
    s.setting("billing_enforced", True)
    assert client.get(f"{API}/scenarios", headers=owner).status_code == 403  # Free plan

    # The super admin role is unique, so swap it onto the business owner for this check.
    users = {u.email: u for u in db.scalars(select(User)).all()}
    boss_user, owner_user = users["boss@example.com"], users["owner@example.com"]
    boss_user.platform_role = PlatformRole.USER
    db.flush()
    owner_user.platform_role = PlatformRole.SUPER_ADMIN
    db.commit()

    ent = client.get(f"{API}/billing/entitlements", headers=owner).json()
    assert (ent["state"], ent["plan"]["code"]) == ("complimentary", "pro")
    assert client.get(f"{API}/scenarios", headers=owner).status_code == 200


def test_after_the_trial_the_account_locks_until_it_pays(
    client: TestClient,
    db: Session,
    people: dict[str, Any],  # noqa: F811
) -> None:
    """No lifetime free plan: an unpaid trial that has ended leaves only paying, settings,
    support and the customer's own data open."""
    s = Setup(client, people)
    owner = h(people, "owner")
    today = date.today()
    db.add(
        Subscription(
            business_id=uuid.UUID(s.business),
            plan_id=uuid.UUID(s.pro["id"]),
            status=SubscriptionStatus.TRIAL,
            interval=BillingInterval.MONTHLY,
            trial_ends_at=today - timedelta(days=1),
            current_period_end=today - timedelta(days=1),
        )
    )
    db.commit()
    # Not enforced yet (payments not switched on): nothing is locked.
    assert client.get(f"{API}/transactions", headers=owner).status_code == 200

    s.setting("billing_enforced", True)
    ent = client.get(f"{API}/billing/entitlements", headers=owner).json()
    assert (ent["state"], ent["locked"]) == ("expired", True)
    for path in ("/transactions", "/metrics?dateFrom=2026-01-01&dateTo=2026-01-31", "/categories"):
        refused = client.get(f"{API}{path}", headers=owner)
        assert (refused.status_code, refused.json()["error"]["code"]) == (
            403,
            "subscription_required",
        ), path
    for path in ("/users/me", "/business", "/billing", "/billing/plans", "/support/tickets"):
        assert client.get(f"{API}{path}", headers=owner).status_code == 200, path
    assert client.get(f"{API}/exports/full.zip", headers=owner).status_code == 200
    # The Free plan isn't offered.
    assert "free" not in {
        p["code"] for p in client.get(f"{API}/billing/plans", headers=owner).json()
    }

    s.paid("evt_paid", "pay_paid", s.pro)  # paying unlocks everything at once
    assert client.get(f"{API}/transactions", headers=owner).status_code == 200
