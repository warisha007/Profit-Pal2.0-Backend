"""Shared fixtures: test settings, a local signing key, and a token factory.

No test talks to a real identity provider or a production database. Integration tests use
TEST_DATABASE_URL (see tests/integration/conftest.py); everything else runs without a DB.
"""

import json
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jwt.algorithms import OKPAlgorithm

from app.core.config import Environment, Settings
from app.main import create_app

BACKEND_DIR = Path(__file__).resolve().parents[1]
load_dotenv(BACKEND_DIR / ".env.test")  # local TEST_DATABASE_URL, if present

TEST_ISSUER = "https://auth.test.profitpal.local"
TEST_AUDIENCE = "profitpal-api-test"
TEST_ORIGIN = "http://localhost:5173"
UNREACHABLE_DATABASE_URL = "postgresql://nobody:hunter2@127.0.0.1:1/unreachable_test"

TokenFactory = Callable[..., str]
SettingsFactory = Callable[..., Settings]


@pytest.fixture(scope="session")
def signing_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture(scope="session")
def key_id() -> str:
    return "test-key-1"


@pytest.fixture(scope="session")
def jwks_file(
    tmp_path_factory: pytest.TempPathFactory, signing_key: Ed25519PrivateKey, key_id: str
) -> Path:
    jwk = OKPAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    jwk.update(kid=key_id, alg="EdDSA", use="sig")
    path = tmp_path_factory.mktemp("auth") / "jwks.json"
    path.write_text(json.dumps({"keys": [jwk]}), encoding="utf-8")
    return path


@pytest.fixture(scope="session")
def make_token(signing_key: Ed25519PrivateKey, key_id: str) -> TokenFactory:
    def factory(
        *,
        subject: str | None = None,
        email: str | None = "owner@example.com",
        name: str | None = "Test Owner",
        expires_in: int = 300,
        omit: tuple[str, ...] = (),
        **overrides: Any,
    ) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "sub": subject or f"user-{uuid.uuid4().hex[:12]}",
            "email": email,
            "name": name,
            "iss": TEST_ISSUER,
            "aud": TEST_AUDIENCE,
            "iat": now,
            "exp": now + expires_in,
            "amr": [{"method": "password", "timestamp": now}],  # as Supabase sends
            "user_metadata": {"email_verified": True},
            **overrides,
        }
        for claim in omit:
            claims.pop(claim, None)
        claims = {k: v for k, v in claims.items() if v is not None}
        return jwt.encode(claims, signing_key, algorithm="EdDSA", headers={"kid": key_id})

    return factory


@pytest.fixture(scope="session")
def settings_factory(jwks_file: Path) -> SettingsFactory:
    def factory(**overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "environment": Environment.TEST,
            "database_url": UNREACHABLE_DATABASE_URL,
            "database_connect_timeout_seconds": 1,
            "database_pool_timeout_seconds": 2,
            "cors_allowed_origins": [TEST_ORIGIN],
            "auth_issuer": TEST_ISSUER,
            "auth_audience": TEST_AUDIENCE,
            "auth_jwks_file": jwks_file,
            "max_request_body_bytes": 1024,
            **overrides,
        }
        return Settings(_env_file=None, **values)

    return factory


@pytest.fixture
def app(settings_factory: SettingsFactory) -> FastAPI:
    return create_app(settings_factory())


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
