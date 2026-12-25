import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.users.models import AccountStatus, User
from tests.conftest import TokenFactory, bearer

ME = "/api/v1/users/me"


def test_first_sign_in_provisions_account(
    client: TestClient, db: Session, make_token: TokenFactory
) -> None:
    token = make_token(subject="auth-1", email="Owner@Example.COM", name="Owner")
    response = client.get(ME, headers=bearer(token))
    assert response.status_code == 200
    body = response.json()
    assert body["email"] == "owner@example.com"
    assert body["displayName"] == "Owner"
    assert body["platformRole"] == "user"
    assert body["hasBusiness"] is False
    assert body["businessRole"] is None
    assert body["permissions"] == ["account.read", "account.update", "business.create"]
    assert set(body) == {
        "id",
        "email",
        "displayName",
        "platformRole",
        "businessRole",
        "permissions",
        "hasBusiness",
        "createdAt",
    }

    second = client.get(ME, headers=bearer(token)).json()
    assert second["id"] == body["id"]
    assert db.scalar(select(func.count()).select_from(User)) == 1


def test_email_change_at_provider_is_synced(client: TestClient, make_token: TokenFactory) -> None:
    client.get(ME, headers=bearer(make_token(subject="auth-1", email="old@example.com")))
    response = client.get(ME, headers=bearer(make_token(subject="auth-1", email="new@example.com")))
    assert response.json()["email"] == "new@example.com"


def test_email_owned_by_another_identity_conflicts(
    client: TestClient, make_token: TokenFactory
) -> None:
    client.get(ME, headers=bearer(make_token(subject="auth-1", email="shared@example.com")))
    response = client.get(
        ME, headers=bearer(make_token(subject="auth-2", email="shared@example.com"))
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "email_in_use"


def test_email_change_to_another_accounts_email_conflicts(
    client: TestClient, make_token: TokenFactory
) -> None:
    client.get(ME, headers=bearer(make_token(subject="auth-1", email="first@example.com")))
    client.get(ME, headers=bearer(make_token(subject="auth-2", email="second@example.com")))
    response = client.get(
        ME, headers=bearer(make_token(subject="auth-2", email="First@Example.com"))
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "email_in_use"
    # The rejected change is rolled back: the account keeps its own email.
    ok = client.get(ME, headers=bearer(make_token(subject="auth-2", email="second@example.com")))
    assert ok.json()["email"] == "second@example.com"


@pytest.mark.parametrize(
    "full_name", ["x" * 121, "Evil\u202eName", "Zero\u200bWidth", "Bad\x00Name"]
)
def test_unsafe_sign_up_name_is_dropped(
    client: TestClient, make_token: TokenFactory, full_name: str
) -> None:
    """user_metadata is user-editable: a name that breaks the profile rules must neither be
    stored nor stop the account from working (it previously caused a 500 on every request)."""
    token = make_token(subject="auth-1", name=None, user_metadata={"full_name": full_name})
    response = client.get(ME, headers=bearer(token))
    assert response.status_code == 200
    assert response.json()["displayName"] is None


def test_new_account_requires_email_claim(client: TestClient, make_token: TokenFactory) -> None:
    response = client.get(ME, headers=bearer(make_token(email=None)))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_token"


def test_profile_display_name_can_be_updated(client: TestClient, make_token: TokenFactory) -> None:
    token = make_token(subject="auth-1", name="Old Name")
    client.get(ME, headers=bearer(token))

    response = client.patch(ME, json={"displayName": "  New Name  "}, headers=bearer(token))
    assert response.status_code == 200
    assert response.json()["displayName"] == "New Name"
    # Later sign-ins do not overwrite the name chosen in ProfitPal.
    assert client.get(ME, headers=bearer(token)).json()["displayName"] == "New Name"


def test_profile_update_cannot_change_role_or_email(
    client: TestClient, make_token: TokenFactory
) -> None:
    token = make_token(subject="auth-1")
    client.get(ME, headers=bearer(token))
    for forbidden in ({"platformRole": "super_admin"}, {"email": "other@example.com"}):
        response = client.patch(ME, json={"displayName": "X", **forbidden}, headers=bearer(token))
        assert response.status_code == 422
        assert response.json()["error"]["details"][0]["type"] == "extra_forbidden"
    assert client.get(ME, headers=bearer(token)).json()["platformRole"] == "user"


@pytest.mark.parametrize(
    "display_name", ["", "   ", "x" * 121, "Bad\x00Name", "Zero\u200bWidth", "Evil\u202eName"]
)
def test_profile_update_validates_display_name(
    client: TestClient, make_token: TokenFactory, display_name: str
) -> None:
    token = make_token(subject="auth-1")
    client.get(ME, headers=bearer(token))
    response = client.patch(ME, json={"displayName": display_name}, headers=bearer(token))
    assert response.status_code == 422


def test_deactivated_account_is_refused(
    client: TestClient, db: Session, make_token: TokenFactory
) -> None:
    token = make_token(subject="auth-1")
    client.get(ME, headers=bearer(token))
    user = db.scalars(select(User)).one()
    user.status = AccountStatus.DEACTIVATED
    db.commit()

    response = client.get(ME, headers=bearer(token))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "account_deactivated"
