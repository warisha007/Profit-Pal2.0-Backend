"""M12: Super Admin platform. Staff never see a workspace without a read-only, time-limited,
logged support session; every admin action is audited."""

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.platform.models import AdminAction, PlatformSetting, Subscription, SupportSession
from app.modules.security import service as security_service
from app.modules.users.models import PlatformRole, User
from tests.conftest import TokenFactory, bearer
from tests.integration.setup_helpers import API, create_business

ADMIN = f"{API}/admin"


@pytest.fixture
def people(client: TestClient, db: Session, make_token: TokenFactory) -> dict[str, Any]:
    tokens = {
        name: make_token(subject=name, email=f"{name}@example.com")
        for name in ("owner", "boss", "admin", "helper")
    }
    create_business(client, tokens["owner"])
    cats = client.get(
        f"{API}/categories", params={"limit": 200}, headers=bearer(tokens["owner"])
    ).json()["items"]
    sales = next(c for c in cats if c["name"] == "Product sales")
    sale = client.post(
        f"{API}/transactions",
        json={
            "kind": "income",
            "categoryId": sales["id"],
            "amount": "5000",
            "occurredOn": date.today().isoformat(),
        },
        headers=bearer(tokens["owner"]),
    )
    assert sale.status_code == 201
    for name in ("boss", "admin", "helper"):
        client.get(f"{API}/users/me", headers=bearer(tokens[name]))  # creates the account
    roles = {
        "boss": PlatformRole.SUPER_ADMIN,
        "admin": PlatformRole.ADMIN,
        "helper": PlatformRole.SUPPORT,
    }
    for name, role in roles.items():
        db.scalars(
            select(User).where(User.email == f"{name}@example.com")
        ).one().platform_role = role
    db.commit()
    business_id = client.get(f"{API}/business", headers=bearer(tokens["owner"])).json()["id"]
    owner_id = db.scalar(select(User.id).where(User.email == "owner@example.com"))
    return {
        "h": {n: bearer(t) for n, t in tokens.items()},
        "business": business_id,
        "owner_id": str(owner_id),
    }


def test_permission_matrix(client: TestClient, people: dict[str, Any]) -> None:
    h = people["h"]
    assert (
        client.get(f"{ADMIN}/overview", headers=h["owner"]).status_code == 403
    )  # customers can't enter
    for staff in ("boss", "admin", "helper"):
        assert client.get(f"{ADMIN}/users", headers=h[staff]).status_code == 200
    reason = {"status": "suspended", "reason": "Testing the matrix"}
    assert (
        client.post(
            f"{ADMIN}/users/{people['owner_id']}/status", json=reason, headers=h["helper"]
        ).status_code
        == 403
    )
    plan = {"code": "pro", "name": "Pro", "monthlyPrice": "2500", "currency": "PKR"}
    assert client.post(f"{ADMIN}/plans", json=plan, headers=h["helper"]).status_code == 403
    assert (
        client.put(
            f"{ADMIN}/users/{people['owner_id']}/role", json={"role": "support"}, headers=h["admin"]
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"{ADMIN}/settings/signups_open", json={"value": False}, headers=h["admin"]
        ).status_code
        == 403
    )
    assert client.get(f"{ADMIN}/audit", headers=h["helper"]).status_code == 403
    # The super admin can make staff, but nobody can create another super admin through the API.
    assert (
        client.put(
            f"{ADMIN}/users/{people['owner_id']}/role",
            json={"role": "super_admin"},
            headers=h["boss"],
        ).status_code
        == 409
    )


def test_no_workspace_without_a_support_session(
    client: TestClient, people: dict[str, Any], db: Session
) -> None:
    h = people["h"]
    # Staff have no business of their own and no business permissions from their role.
    me = client.get(f"{API}/users/me", headers=h["admin"]).json()
    assert me["hasBusiness"] is False and "business.read" not in me["permissions"]
    assert client.get(f"{API}/transactions", headers=h["admin"]).status_code in {403, 409}

    started = client.post(
        f"{ADMIN}/support-sessions",
        json={
            "businessId": people["business"],
            "reason": "Customer asked why profit looks low",
            "minutes": 15,
        },
        headers=h["helper"],
    )
    assert started.status_code == 201, started.text
    session_id = started.json()["id"]
    support = {**h["helper"], "X-Support-Session": session_id}
    listed = client.get(f"{API}/transactions", headers=support)
    assert (
        listed.status_code == 200 and listed.json()["total"] == 1
    )  # the owner's records, read-only
    me = client.get(f"{API}/users/me", headers=support).json()
    assert me["hasBusiness"] is True and "business.manage" not in me["permissions"]
    write = client.post(f"{API}/business/onboarding/complete", headers=support)
    assert (write.status_code, write.json()["error"]["code"]) == (403, "support_read_only")
    # Another staff member can't use this session.
    assert (
        client.get(
            f"{API}/transactions", headers={**h["admin"], "X-Support-Session": session_id}
        ).status_code
        == 403
    )
    # Every request in the session is logged.
    logged = db.scalar(
        select(func.count()).where(
            AdminAction.action == "support_request", AdminAction.target_id == people["business"]
        )
    )
    assert (logged or 0) >= 3

    # Ended: no more access.
    client.post(f"{ADMIN}/support-sessions/{session_id}/end", headers=h["helper"])
    assert client.get(f"{API}/transactions", headers=support).status_code == 403
    # Expired: no more access.
    again = client.post(
        f"{ADMIN}/support-sessions",
        json={
            "businessId": people["business"],
            "reason": "Second look at the import",
            "minutes": 5,
        },
        headers=h["helper"],
    ).json()
    row = db.get(SupportSession, again["id"])
    assert row is not None
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    assert (
        client.get(
            f"{API}/transactions", headers={**h["helper"], "X-Support-Session": again["id"]}
        ).status_code
        == 403
    )
    too_long = client.post(
        f"{ADMIN}/support-sessions",
        json={"businessId": people["business"], "reason": "Too long a session", "minutes": 120},
        headers=h["helper"],
    )
    assert too_long.status_code == 422


def test_account_states_are_distinct_and_recorded(
    client: TestClient, people: dict[str, Any]
) -> None:
    h, owner = people["h"], people["owner_id"]
    url = f"{ADMIN}/users/{owner}/status"
    assert (
        client.post(
            url, json={"status": "suspended", "reason": "Unpaid invoices"}, headers=h["admin"]
        ).status_code
        == 204
    )
    blocked = client.get(f"{API}/users/me", headers=h["owner"])
    assert (blocked.status_code, blocked.json()["error"]["code"]) == (403, "account_suspended")
    client.post(url, json={"status": "active", "reason": "Paid now"}, headers=h["admin"])
    assert client.get(f"{API}/users/me", headers=h["owner"]).status_code == 200
    client.post(url, json={"status": "deactivated", "reason": "Asked to close"}, headers=h["admin"])
    assert (
        client.get(f"{API}/users/me", headers=h["owner"]).json()["error"]["code"]
        == "account_deactivated"
    )
    profile = client.get(f"{ADMIN}/users/{owner}", headers=h["admin"]).json()
    assert [(e["from"], e["to"]) for e in profile["history"]] == [
        ("active", "deactivated"),
        ("suspended", "active"),
        ("active", "suspended"),
    ]
    assert (
        client.post(
            url, json={"status": "deleted", "reason": "Asked to delete"}, headers=h["admin"]
        ).status_code
        == 204
    )
    deleted = client.get(f"{ADMIN}/users/{owner}", headers=h["admin"]).json()
    assert deleted["email"].endswith("@deleted.invalid") and deleted["status"] == "deleted"
    assert (
        client.post(
            url, json={"status": "active", "reason": "Undo please"}, headers=h["admin"]
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"{ADMIN}/users/{people['owner_id']}/status",
            json={"status": "suspended", "reason": "Myself"},
            headers=h["admin"],
        ).status_code
        == 409
    )
    actions = {a["action"] for a in client.get(f"{ADMIN}/audit", headers=h["boss"]).json()}
    assert {
        "account_suspended",
        "account_active",
        "account_deactivated",
        "account_deleted",
    } <= actions


def test_billing_and_settings(client: TestClient, people: dict[str, Any]) -> None:
    h = people["h"]
    plan = client.post(
        f"{ADMIN}/plans",
        json={
            "code": "pro",
            "name": "Pro",
            "monthlyPrice": "2500",
            "currency": "PKR",
            "features": ["AI assistant"],
        },
        headers=h["admin"],
    ).json()
    assert (
        client.put(
            f"{ADMIN}/businesses/{people['business']}/subscription",
            json={"planId": plan["id"], "status": "active"},
            headers=h["admin"],
        ).status_code
        == 200
    )
    paid = client.post(
        f"{ADMIN}/payments",
        json={
            "businessId": people["business"],
            "amount": "2500",
            "currency": "PKR",
            "paidOn": date.today().isoformat(),
            "reference": "TRX-1",
        },
        headers=h["admin"],
    ).json()
    partial = client.post(
        f"{ADMIN}/payments/{paid['id']}/refund",
        json={"amount": "500", "reason": "Pro-rated refund"},
        headers=h["admin"],
    ).json()
    assert (partial["status"], partial["refundedAmount"]) == ("partially_refunded", "500.00")
    over = client.post(
        f"{ADMIN}/payments/{paid['id']}/refund",
        json={"amount": "2500", "reason": "Too much refund"},
        headers=h["admin"],
    )
    assert over.status_code == 422
    overview = client.get(f"{ADMIN}/overview", headers=h["helper"]).json()
    assert overview["monthlyRecurringRevenue"] == {"PKR": "2500.00"}
    assert overview["revenueByMonth"][-1]["amount"] == "2000.00"
    assert overview["users"]["active"] >= 4

    assert (
        client.put(
            f"{ADMIN}/settings/ai_assistant_enabled", json={"value": False}, headers=h["boss"]
        ).status_code
        == 200
    )
    off = client.post(
        f"{API}/assistant/ask", json={"question": "How much profit?"}, headers=h["owner"]
    )
    assert (off.status_code, off.json()["error"]["code"]) == (409, "ai_disabled")
    assert (
        client.put(
            f"{ADMIN}/settings/ai_assistant_enabled", json={"value": "no"}, headers=h["boss"]
        ).status_code
        == 422
    )
    assert (
        client.get(f"{ADMIN}/businesses", headers=h["helper"]).json()[0]["name"] == "Alpha Traders"
    )


def test_admin_guard_blocks_outsiders_stale_sign_ins_networks_and_floods(
    client: TestClient,
    db: Session,
    people: dict[str, Any],
    make_token: TokenFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = people["h"]
    # A normal account is refused, and the attempt is recorded.
    denied = client.get(f"{ADMIN}/overview", headers=h["owner"])
    assert (denied.status_code, denied.json()["error"]["code"]) == (403, "permission_denied")
    assert db.scalar(select(func.count()).where(AdminAction.action == "admin_access_denied"))

    # Staff must have actually signed in recently; refreshing a session doesn't count.
    long_ago = int((datetime.now(UTC) - timedelta(hours=13)).timestamp())
    for amr in ([{"method": "password", "timestamp": long_ago}], None):
        stale = make_token(subject="boss", email="boss@example.com", amr=amr)
        refused = client.get(f"{ADMIN}/overview", headers=bearer(stale))
        assert (refused.status_code, refused.json()["error"]["code"]) == (403, "reauth_required")

    # IP allow-list: you can't save one that locks yourself out; a set one blocks others.
    locked_out = client.put(
        f"{ADMIN}/settings/admin_ip_allowlist", json={"value": "203.0.113.7"}, headers=h["boss"]
    )
    assert (locked_out.status_code, locked_out.json()["error"]["code"]) == (
        422,
        "ip_not_in_allowlist",
    )
    bad = client.put(
        f"{ADMIN}/settings/admin_ip_allowlist", json={"value": "not-an-ip"}, headers=h["boss"]
    )
    assert bad.status_code == 422
    boss_id = db.scalar(select(User.id).where(User.email == "boss@example.com"))
    db.add(PlatformSetting(key="admin_ip_allowlist", value="203.0.113.0/24", updated_by=boss_id))
    db.commit()
    blocked = client.get(f"{ADMIN}/overview", headers=h["boss"])
    assert (blocked.status_code, blocked.json()["error"]["code"]) == (403, "ip_not_allowed")
    db.delete(db.get(PlatformSetting, "admin_ip_allowlist"))
    db.commit()

    # Rate limit per account.
    monkeypatch.setattr("app.modules.platform.guard.READS_PER_MINUTE", 3)
    monkeypatch.setattr("app.modules.platform.guard._recent", {})
    codes = [client.get(f"{ADMIN}/overview", headers=h["helper"]).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]


def test_account_approval_and_settings_catalog(
    client: TestClient, people: dict[str, Any], make_token: TokenFactory
) -> None:
    h = people["h"]
    catalog = client.get(f"{ADMIN}/settings/catalog", headers=h["helper"]).json()
    by_key = {s["key"]: s for s in catalog}
    assert "require_account_approval" not in by_key  # no manual approval of new accounts
    assert by_key["assistant_daily_limit"]["group"] == "AI features"
    too_big = client.put(
        f"{ADMIN}/settings/assistant_daily_limit", json={"value": 9999}, headers=h["boss"]
    )
    assert too_big.status_code == 422
    assert (
        client.put(f"{ADMIN}/settings/assistant_daily_limit", json={"value": 5}, headers=h["admin"])
    ).status_code == 403  # only the super admin changes settings

    # New accounts are active at once: no approval step.
    newcomer = bearer(make_token(subject="newcomer", email="newcomer@example.com"))
    assert client.get(f"{API}/users/me", headers=newcomer).status_code == 200

    client.put(
        f"{ADMIN}/settings/maintenance_message",
        json={"value": "  Maintenance tonight at 11pm  "},
        headers=h["boss"],
    )
    notice = client.get(f"{API}/platform/notice", headers=h["owner"]).json()
    assert notice == {"message": "Maintenance tonight at 11pm"}


def test_activity_sign_ins_and_overview_metrics(
    client: TestClient, db: Session, people: dict[str, Any], make_token: TokenFactory
) -> None:
    h = people["h"]
    owner = people["owner_id"]
    for _ in range(3):  # many requests from one sign-in are one sign-in
        client.get(f"{API}/users/me", headers=h["owner"])
    later = int(datetime.now(UTC).timestamp()) + 5
    again = make_token(
        subject="owner",
        email="owner@example.com",
        amr=[{"method": "otp", "timestamp": later}],
    )
    client.get(f"{API}/users/me", headers={**bearer(again), "User-Agent": "TestBrowser/1.0"})

    activity = client.get(f"{ADMIN}/users/{owner}/activity", headers=h["admin"]).json()
    assert [s["method"] for s in activity["signIns"]] == ["otp", "password"]
    assert activity["signIns"][0]["userAgent"] == "TestBrowser/1.0"
    assert activity["activeDays30"] == 1 and activity["lastSeenAt"]
    row = next(
        u
        for u in client.get(f"{ADMIN}/users", headers=h["admin"]).json()["items"]
        if u["id"] == owner
    )
    assert row["lastLoginAt"] and row["lastSeenAt"]

    # Sign-in history across the platform is for the audit permission only.
    assert client.get(f"{ADMIN}/sign-ins", headers=h["helper"]).status_code == 403
    history = client.get(f"{ADMIN}/sign-ins", headers=h["boss"]).json()
    assert {"owner@example.com", "boss@example.com"} <= {s["email"] for s in history}

    plan = client.post(
        f"{ADMIN}/plans",
        json={"code": "basic", "name": "Basic", "monthlyPrice": "1000", "currency": "PKR"},
        headers=h["admin"],
    ).json()
    url = f"{ADMIN}/businesses/{people['business']}/subscription"
    client.put(url, json={"planId": plan["id"], "status": "active"}, headers=h["admin"])
    before = client.get(f"{ADMIN}/overview", headers=h["helper"]).json()
    assert before["annualRecurringRevenue"] == {"PKR": "12000.00"}
    assert before["churnRate30Days"] == "0.0"
    client.put(url, json={"planId": plan["id"], "status": "cancelled"}, headers=h["admin"])
    overview = client.get(f"{ADMIN}/overview", headers=h["helper"]).json()
    assert (overview["cancelled30Days"], overview["churnRate30Days"]) == (1, "100.0")
    assert overview["dailyActive"] >= 4 and overview["activeNow"] >= 4
    assert overview["totalUsers"] >= 4 and overview["signIns7Days"] >= 5
    assert len(overview["activityByDay"]) == 30
    assert overview["activityByDay"][-1]["active"] >= 4

    status = client.get(f"{ADMIN}/system-status", headers=h["helper"]).json()
    assert status["database"]["ok"] is True and status["database"]["schemaVersion"]


def test_subscription_lifecycle_and_history(
    client: TestClient, db: Session, people: dict[str, Any]
) -> None:
    h = people["h"]
    today = datetime.now(UTC).date()  # subscription dates are kept in UTC

    def plan(code: str, monthly: str, yearly: str | None) -> dict[str, Any]:
        body = {"code": code, "name": code.title(), "monthlyPrice": monthly, "currency": "PKR"}
        created: dict[str, Any] = client.post(
            f"{ADMIN}/plans",
            json={**body, "yearlyPrice": yearly, "trialDays": 7},
            headers=h["admin"],
        ).json()
        return created

    basic, pro = plan("basic", "1000", None), plan("pro", "2500", "24000")
    assert (pro["yearlyPrice"], pro["trialDays"]) == ("24000.00", 7)
    no_yearly = client.post(
        f"{ADMIN}/subscriptions",
        json={"businessId": people["business"], "planId": basic["id"], "interval": "yearly"},
        headers=h["admin"],
    )
    assert (no_yearly.status_code, no_yearly.json()["error"]["code"]) == (422, "no_yearly_price")

    sub = client.post(
        f"{ADMIN}/subscriptions",
        json={"businessId": people["business"], "planId": basic["id"], "trial": True},
        headers=h["admin"],
    ).json()
    assert (sub["status"], sub["trialEndsAt"]) == ("trial", (today + timedelta(days=7)).isoformat())
    base = f"{ADMIN}/subscriptions/{sub['id']}"
    assert client.post(base + "/renew", headers=h["helper"]).status_code == 403  # support: view

    extended = client.post(
        base + "/extend-trial",
        json={"days": 5, "reason": "Asked for more time"},
        headers=h["admin"],
    ).json()
    assert extended["trialEndsAt"] == (today + timedelta(days=12)).isoformat()

    up = client.post(
        base + "/change-plan",
        json={"planId": pro["id"], "interval": "yearly", "reason": "Wants the assistant"},
        headers=h["admin"],
    ).json()
    assert (up["plan"], up["interval"], up["price"]) == ("Pro", "yearly", "24000.00")
    renewed = client.post(base + "/renew", headers=h["admin"]).json()
    assert renewed["status"] == "active" and renewed["trialEndsAt"] is None
    assert renewed["currentPeriodEnd"] == today.replace(year=today.year + 1).isoformat()
    overview = client.get(f"{ADMIN}/overview", headers=h["admin"]).json()
    assert overview["monthlyRecurringRevenue"] == {"PKR": "2000.00"}  # 24,000 / 12

    later = client.post(
        base + "/cancel",
        json={"reason": "Closing the shop", "atPeriodEnd": True},
        headers=h["admin"],
    ).json()
    assert (later["status"], later["cancelAtPeriodEnd"]) == ("active", True)
    assert client.post(base + "/resume", headers=h["admin"]).json()["cancelAtPeriodEnd"] is False
    down = client.post(
        base + "/change-plan",
        json={"planId": basic["id"], "interval": "monthly", "reason": "Cheaper plan please"},
        headers=h["admin"],
    ).json()
    assert down["plan"] == "Basic"

    # A paid period running out makes it past due on its own.
    row = db.get(Subscription, uuid.UUID(sub["id"]))
    assert row is not None
    row.current_period_end = today - timedelta(days=1)
    db.commit()
    listed = client.get(f"{ADMIN}/subscriptions", headers=h["helper"]).json()
    assert [s["status"] for s in listed] == ["past_due"]
    now_cancelled = client.post(
        base + "/cancel", json={"reason": "Did not pay", "atPeriodEnd": False}, headers=h["admin"]
    ).json()
    assert now_cancelled["status"] == "cancelled" and now_cancelled["cancelledAt"]

    history = client.get(base + "/history", headers=h["helper"]).json()
    assert [e["action"] for e in reversed(history)] == [
        "started",
        "trial_extended",
        "upgraded",
        "renewed",
        "cancel_scheduled",
        "resumed",
        "downgraded",
        "period_ended",
        "cancelled",
    ]
    assert history[1]["by"] == "automatic"  # period_ended
    assert history[0]["by"] == "admin@example.com"


def test_analytics(client: TestClient, people: dict[str, Any]) -> None:
    h = people["h"]
    for name in ("boss", "admin", "helper"):
        client.get(f"{API}/users/me", headers=h[name])
    plan = client.post(
        f"{ADMIN}/plans",
        json={"code": "pro", "name": "Pro", "monthlyPrice": "3000", "currency": "PKR"},
        headers=h["admin"],
    ).json()
    sub = client.post(
        f"{ADMIN}/subscriptions",
        json={"businessId": people["business"], "planId": plan["id"], "trial": True},
        headers=h["admin"],
    ).json()
    client.post(f"{ADMIN}/subscriptions/{sub['id']}/renew", headers=h["admin"])  # trial -> paid
    client.post(
        f"{ADMIN}/payments",
        json={
            "businessId": people["business"],
            "amount": "3000",
            "currency": "PKR",
            "paidOn": date.today().isoformat(),
        },
        headers=h["admin"],
    )

    report = client.get(f"{ADMIN}/analytics", headers=h["helper"]).json()
    this_month = report["growth"][-1]
    assert this_month["newUsers"] >= 4 and this_month["newBusinesses"] >= 1
    assert this_month["totalUsers"] >= 4 and len(report["growth"]) == 12
    cohort = report["retention"][-1]
    assert cohort["size"] >= 4 and cohort["retained"] == ["100.0"]  # everyone active this month
    features = {f["key"]: f for f in report["features"]}
    assert (features["manual"]["uses30Days"], features["manual"]["businesses"]) == (1, 1)
    assert features["manual"]["adoption"] == "100.0" and features["scenarios"]["uses30Days"] == 0
    assert report["acquisition"]["businessesByType"] == {"product": 1}
    subs = report["subscriptions"]
    assert (subs["trialsStarted"], subs["trialsConverted"], subs["trialConversionRate"]) == (
        1,
        1,
        "100.0",
    )
    revenue = report["revenue"]
    assert revenue["mrrByPlan"] == [
        {"plan": "Pro", "currency": "PKR", "subscriptions": 1, "mrr": "3000.00"}
    ]
    assert revenue["averageRevenuePerCustomer"] == {"PKR": "3000.00"}
    assert revenue["lifetimeValue"] == {} and revenue["lifetimeValueNote"]
    assert report["engagement"]["monthlyActive"] >= 4

    client.post(
        f"{ADMIN}/subscriptions/{sub['id']}/cancel",
        json={"reason": "Closing down", "atPeriodEnd": False},
        headers=h["admin"],
    )
    after = client.get(f"{ADMIN}/analytics", headers=h["helper"]).json()
    assert after["subscriptions"]["byMonth"][-1] == {
        "month": date.today().strftime("%Y-%m"),
        "started": 1,
        "cancelled": 1,
    }
    assert client.get(f"{ADMIN}/analytics", headers=h["owner"]).status_code == 403


def test_support_tickets_and_customer_notes(
    client: TestClient,
    people: dict[str, Any],
    make_token: TokenFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = people["h"]
    opened = client.post(
        f"{API}/support/tickets",
        json={
            "category": "problem",
            "subject": "Profit looks wrong",
            "body": "Line one\nLine two",
        },
        headers=h["owner"],
    )
    assert opened.status_code == 201
    ticket = opened.json()
    assert ticket["priority"] == "high" and ticket["number"] >= 1001
    bad = client.post(
        f"{API}/support/tickets",
        json={"category": "question", "subject": "Hi", "body": "bad\x07text"},
        headers=h["owner"],
    )
    assert bad.status_code == 422

    stranger = bearer(make_token(subject="stranger", email="stranger@example.com"))
    assert client.get(f"{API}/support/tickets/{ticket['id']}", headers=stranger).status_code == 404

    url = f"{ADMIN}/tickets/{ticket['id']}"
    assert client.get(f"{ADMIN}/tickets/summary", headers=h["helper"]).json()["unread"] == 1
    queue = client.get(f"{ADMIN}/tickets", params={"status": "open"}, headers=h["helper"]).json()
    assert [t["subject"] for t in queue] == ["Profit looks wrong"] and queue[0]["unread"]
    client.post(
        url + "/messages",
        json={"body": "Customer is on the old plan", "internal": True},
        headers=h["helper"],
    )
    client.post(url + "/messages", json={"body": "Can you share the month?"}, headers=h["helper"])
    detail = client.get(url, headers=h["helper"]).json()
    assert detail["status"] == "waiting_on_customer"
    assert detail["customer"]["email"] == "owner@example.com"
    assert [m["internal"] for m in detail["messages"]] == [False, True, False]

    mine = client.get(f"{API}/support/tickets", headers=h["owner"]).json()
    assert mine[0]["unread"] is True
    seen = client.get(f"{API}/support/tickets/{ticket['id']}", headers=h["owner"]).json()
    assert [m["body"] for m in seen["messages"]] == [
        "Line one\nLine two",
        "Can you share the month?",
    ]
    assert seen["messages"][1]["author"] == "ProfitPal support"  # no staff names, no notes
    assert client.get(f"{API}/support/tickets", headers=h["owner"]).json()[0]["unread"] is False

    client.post(
        f"{API}/support/tickets/{ticket['id']}/messages",
        json={"body": "November"},
        headers=h["owner"],
    )
    assert client.get(url, headers=h["helper"]).json()["status"] == "open"

    # Support staff take tickets themselves; only admins hand them to others.
    admin_id = next(
        s["id"]
        for s in client.get(f"{ADMIN}/staff", headers=h["helper"]).json()
        if s["email"] == "admin@example.com"
    )
    assert client.patch(url, json={"assigneeId": admin_id}, headers=h["helper"]).status_code == 403
    assert client.patch(url, json={"assigneeId": admin_id}, headers=h["admin"]).status_code == 200
    to_customer = client.patch(url, json={"assigneeId": people["owner_id"]}, headers=h["admin"])
    assert to_customer.status_code == 422
    resolved = client.patch(
        url, json={"status": "resolved", "priority": "urgent"}, headers=h["helper"]
    ).json()
    assert resolved["status"] == "resolved" and resolved["resolvedAt"]
    client.patch(url, json={"status": "closed"}, headers=h["helper"])
    closed = client.post(
        f"{API}/support/tickets/{ticket['id']}/messages",
        json={"body": "One more thing"},
        headers=h["owner"],
    )
    assert (closed.status_code, closed.json()["error"]["code"]) == (409, "ticket_closed")
    assert client.patch(url, json={"status": "open"}, headers=h["owner"]).status_code == 403

    # Customer notes (CRM): staff only.
    notes_url = f"{ADMIN}/users/{people['owner_id']}/notes"
    client.post(notes_url, json={"body": "Prefers WhatsApp"}, headers=h["helper"])
    assert [n["body"] for n in client.get(notes_url, headers=h["admin"]).json()] == [
        "Prefers WhatsApp"
    ]
    assert client.get(notes_url, headers=h["owner"]).status_code == 403
    actions = {a["action"] for a in client.get(f"{ADMIN}/audit", headers=h["boss"]).json()}
    assert {"ticket_replied", "ticket_note_added", "ticket_updated", "customer_note_added"} <= (
        actions
    )

    monkeypatch.setattr("app.modules.support.service.MAX_OPEN_TICKETS", 1)
    client.post(
        f"{API}/support/tickets",
        json={"category": "question", "subject": "First", "body": "Hello there"},
        headers=stranger,
    )
    flood = client.post(
        f"{API}/support/tickets",
        json={"category": "question", "subject": "Second", "body": "Hello again"},
        headers=stranger,
    )
    assert flood.status_code == 429


def test_security_events_alerts_and_api_activity(
    client: TestClient,
    people: dict[str, Any],
    make_token: TokenFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = people["h"]
    monkeypatch.setattr("app.modules.security.service._throttle", {})
    monkeypatch.setattr("app.modules.security.service.FLUSH_EVERY_SECONDS", 0)
    sec = f"{ADMIN}/security"

    for _ in range(20):  # someone trying forged tokens
        client.get(f"{API}/users/me", headers={"Authorization": "Bearer not-a-real-token"})
    for _ in range(3):  # a customer trying the admin area
        client.get(f"{ADMIN}/overview", headers=h["owner"])
    later = int(datetime.now(UTC).timestamp()) + 5
    new_device = make_token(
        subject="boss", email="boss@example.com", amr=[{"method": "password", "timestamp": later}]
    )
    client.get(f"{API}/users/me", headers={**bearer(new_device), "User-Agent": "NewBrowser/2"})

    security_service.wait_for_background_events()  # forged-token events are written on the side
    assert client.get(f"{sec}/summary", headers=h["helper"]).status_code == 403  # audit only
    summary = client.get(f"{sec}/summary", headers=h["admin"]).json()
    assert summary["events24h"]["invalid_token"] == 20
    assert summary["openAlerts"]["danger"] >= 2
    open_alerts = {a["rule"]: a for a in client.get(f"{sec}/alerts", headers=h["admin"]).json()}
    assert {"token_probing", "admin_probing", "staff_new_device"} <= set(open_alerts)
    assert open_alerts["admin_probing"]["account"] == "owner@example.com"

    reviewed = client.post(
        f"{sec}/alerts/{open_alerts['admin_probing']['id']}/review",
        json={"status": "reviewed", "note": "Talked to the owner"},
        headers=h["admin"],
    ).json()
    assert reviewed["status"] == "reviewed"
    assert "admin_probing" not in {
        a["rule"] for a in client.get(f"{sec}/alerts", headers=h["admin"]).json()
    }

    client.post(
        f"{ADMIN}/users/{people['owner_id']}/status",
        json={"status": "suspended", "reason": "Security check"},
        headers=h["admin"],
    )
    accounts = client.get(f"{sec}/events", params={"group": "accounts"}, headers=h["admin"]).json()
    assert accounts[0]["kind"] == "account_suspended" and accounts[0]["severity"] == "warning"
    access = client.get(f"{sec}/events", params={"group": "access"}, headers=h["admin"]).json()
    assert {"invalid_token", "admin_access_denied", "staff_new_device"} <= {
        e["kind"] for e in access
    }

    activity = client.get(f"{sec}/api-activity", headers=h["admin"]).json()
    assert len(activity["timeline"]) == 24
    assert activity["timeline"][-1]["refused"] >= 20  # the forged tokens (401)
    assert any(a["area"] == "admin" for a in activity["areas"])


def test_feature_flags_and_export_history(client: TestClient, people: dict[str, Any]) -> None:
    h = people["h"]
    url = f"{ADMIN}/features/scenarios"
    assert client.put(url, json={"enabled": False}, headers=h["admin"]).status_code == 403
    assert client.put(url, json={"enabled": False}, headers=h["boss"]).status_code == 200
    off = client.get(f"{API}/scenarios", headers=h["owner"])
    assert (off.status_code, off.json()["error"]["code"]) == (403, "feature_disabled")
    assert client.get(f"{API}/platform/features", headers=h["owner"]).json()["scenarios"] is False

    # Back on for one business only (e.g. a beta), then following the global switch again.
    business_url = f"{url}/businesses/{people['business']}"
    client.put(business_url, json={"enabled": True}, headers=h["boss"])
    assert client.get(f"{API}/scenarios", headers=h["owner"]).status_code == 200
    flags = {f["key"]: f for f in client.get(f"{ADMIN}/features", headers=h["helper"]).json()}
    assert flags["scenarios"]["enabled"] is False
    assert [o["enabled"] for o in flags["scenarios"]["overrides"]] == [True]
    client.put(business_url, json={"enabled": None}, headers=h["boss"])
    assert client.get(f"{API}/scenarios", headers=h["owner"]).status_code == 403
    assert client.get(f"{API}/transactions", headers=h["owner"]).status_code == 200  # not flagged

    exported = client.get(f"{API}/exports/transactions.csv", headers=h["owner"])
    assert exported.status_code == 200
    history = client.get(
        f"{ADMIN}/security/events", params={"group": "exports"}, headers=h["admin"]
    ).json()
    assert history[0]["account"] == "owner@example.com"
    assert history[0]["details"]["what"] == "transactions"
