import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.modules.businesses.models import Business, BusinessType
from app.modules.users.models import PlatformRole, User
from tests.conftest import TokenFactory, bearer


def _sign_in(client: TestClient, db: Session, token: str) -> User:
    assert client.get("/api/v1/users/me", headers=bearer(token)).status_code == 200
    user = db.scalars(select(User).order_by(User.created_at.desc())).first()
    assert user is not None
    return user


def _add_business(db: Session, owner: User, name: str) -> Business:
    business = Business(owner_user_id=owner.id, name=name, business_type=BusinessType.PRODUCT)
    db.add(business)
    db.commit()
    return business


def test_each_user_only_reaches_their_own_business(
    client: TestClient, db: Session, make_token: TokenFactory
) -> None:
    token_a = make_token(subject="auth-a", email="a@example.com")
    token_b = make_token(subject="auth-b", email="b@example.com")
    business_a = _add_business(db, _sign_in(client, db, token_a), "Alpha Traders")
    business_b = _add_business(db, _sign_in(client, db, token_b), "Beta Services")

    assert client.get("/_test/my-business", headers=bearer(token_a)).json() == {
        "id": str(business_a.id),
        "name": "Alpha Traders",
    }
    assert client.get("/_test/my-business", headers=bearer(token_b)).json()["id"] == str(
        business_b.id
    )


def test_user_without_business_is_told_to_set_up(
    client: TestClient, make_token: TokenFactory
) -> None:
    response = client.get("/_test/my-business", headers=bearer(make_token()))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "business_not_set_up"


def test_one_business_per_account(
    client: TestClient, db: Session, make_token: TokenFactory
) -> None:
    owner = _sign_in(client, db, make_token())
    _add_business(db, owner, "First")
    with pytest.raises(IntegrityError):
        _add_business(db, owner, "Second")
    db.rollback()


def test_deleting_owner_never_cascades_to_business(
    client: TestClient, db: Session, make_token: TokenFactory
) -> None:
    owner = _sign_in(client, db, make_token())
    _add_business(db, owner, "Keep Me")
    db.delete(owner)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_only_one_super_admin_can_exist(
    client: TestClient, db: Session, make_token: TokenFactory
) -> None:
    first = _sign_in(client, db, make_token(email="one@example.com"))
    second = _sign_in(client, db, make_token(email="two@example.com"))
    first.platform_role = PlatformRole.SUPER_ADMIN
    db.commit()

    second.platform_role = PlatformRole.SUPER_ADMIN
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_super_admin_route_requires_super_admin(
    client: TestClient, db: Session, make_token: TokenFactory
) -> None:
    token = make_token(email="boss@example.com")
    user = _sign_in(client, db, token)
    denied = client.get("/_test/admin-only", headers=bearer(token))
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "permission_denied"

    user.platform_role = PlatformRole.SUPER_ADMIN
    db.commit()
    response = client.get("/_test/admin-only", headers=bearer(token))
    assert response.status_code == 200
    assert response.json() == {"email": "boss@example.com"}


def test_business_owner_gets_owner_role_and_permissions(
    client: TestClient, db: Session, make_token: TokenFactory
) -> None:
    token = make_token()
    _add_business(db, _sign_in(client, db, token), "Alpha Traders")
    body = client.get("/api/v1/users/me", headers=bearer(token)).json()
    assert body["hasBusiness"] is True
    assert body["businessRole"] == "owner"
    assert body["permissions"] == [
        "account.read",
        "account.update",
        "business.create",
        "business.manage",
        "business.read",
    ]


def test_super_admin_permissions_include_admin_access(
    client: TestClient, db: Session, make_token: TokenFactory
) -> None:
    token = make_token()
    user = _sign_in(client, db, token)
    user.platform_role = PlatformRole.SUPER_ADMIN
    db.commit()
    body = client.get("/api/v1/users/me", headers=bearer(token)).json()
    assert body["platformRole"] == "super_admin"
    assert "admin.access" in body["permissions"]
    assert body["businessRole"] is None
