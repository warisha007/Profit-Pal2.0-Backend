import json
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jwt import PyJWK, PyJWKSet

from app.infrastructure.authentication.token_verifier import (
    InvalidTokenError,
    RemoteJWKSResolver,
    SigningKeysUnavailableError,
    StaticJWKSResolver,
    TokenVerifier,
)
from tests.conftest import TEST_AUDIENCE, TEST_ISSUER, TokenFactory


@pytest.fixture
def verifier(jwks_file: Path) -> TokenVerifier:
    return TokenVerifier(
        StaticJWKSResolver.from_file(jwks_file),
        issuer=TEST_ISSUER,
        audience=TEST_AUDIENCE,
        algorithms=["EdDSA"],
        leeway_seconds=0,
    )


def test_valid_token_yields_identity(verifier: TokenVerifier, make_token: TokenFactory) -> None:
    identity = verifier.verify(make_token(subject="abc-123", email="Owner@Example.com"))
    assert identity.subject == "abc-123"
    assert identity.email == "Owner@Example.com"
    assert identity.name == "Test Owner"


def test_supabase_user_metadata_name_preferred(
    verifier: TokenVerifier, make_token: TokenFactory
) -> None:
    token = make_token(name=None, user_metadata={"full_name": "  Warisha Asad  "})
    assert verifier.verify(token).name == "Warisha Asad"


def test_supabase_anonymous_session_rejected(
    verifier: TokenVerifier, make_token: TokenFactory
) -> None:
    with pytest.raises(InvalidTokenError, match="anonymous"):
        verifier.verify(make_token(is_anonymous=True))


@pytest.mark.parametrize(
    "overrides",
    [
        {"expires_in": -60},
        {"iss": "https://evil.example.com"},
        {"aud": "some-other-api"},
        {"nbf": int(time.time()) + 3600},
        {"omit": ("sub",)},
        {"omit": ("exp",)},
        {"omit": ("aud",)},
        {"subject": "   "},
    ],
    ids=[
        "expired",
        "issuer",
        "audience",
        "not-yet-valid",
        "no-sub",
        "no-exp",
        "no-aud",
        "blank-sub",
    ],
)
def test_invalid_claims_rejected(
    verifier: TokenVerifier, make_token: TokenFactory, overrides: dict[str, object]
) -> None:
    with pytest.raises(InvalidTokenError):
        verifier.verify(make_token(**overrides))


def test_tampered_payload_rejected(verifier: TokenVerifier, make_token: TokenFactory) -> None:
    header, _, signature = make_token().split(".")
    forged_payload = jwt.utils.base64url_encode(json.dumps({"sub": "admin"}).encode()).decode()
    with pytest.raises(InvalidTokenError):
        verifier.verify(f"{header}.{forged_payload}.{signature}")


def test_token_from_unknown_key_rejected(verifier: TokenVerifier) -> None:
    other_key = Ed25519PrivateKey.generate()
    now = int(time.time())
    claims = {"sub": "x", "iss": TEST_ISSUER, "aud": TEST_AUDIENCE, "iat": now, "exp": now + 60}
    token = jwt.encode(claims, other_key, algorithm="EdDSA", headers={"kid": "test-key-1"})
    with pytest.raises(InvalidTokenError):
        verifier.verify(token)


def test_unsigned_token_rejected(verifier: TokenVerifier) -> None:
    now = int(time.time())
    claims = {"sub": "x", "iss": TEST_ISSUER, "aud": TEST_AUDIENCE, "iat": now, "exp": now + 60}
    token = jwt.encode(claims, key="", algorithm="none")
    with pytest.raises(InvalidTokenError, match="algorithm"):
        verifier.verify(token)


def test_hmac_with_public_key_rejected(
    verifier: TokenVerifier, signing_key: Ed25519PrivateKey
) -> None:
    """Classic algorithm-confusion attack: HS256 'signed' with the public key."""
    public_bytes = signing_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    now = int(time.time())
    claims = {"sub": "x", "iss": TEST_ISSUER, "aud": TEST_AUDIENCE, "iat": now, "exp": now + 60}
    token = jwt.encode(claims, public_bytes, algorithm="HS256", headers={"kid": "test-key-1"})
    with pytest.raises(InvalidTokenError, match="algorithm"):
        verifier.verify(token)


@pytest.mark.parametrize("garbage", ["", "not-a-jwt", "a.b.c"])
def test_malformed_tokens_rejected(verifier: TokenVerifier, garbage: str) -> None:
    with pytest.raises(InvalidTokenError):
        verifier.verify(garbage)


def test_static_resolver_rejects_unknown_key_id(jwks_file: Path) -> None:
    resolver = StaticJWKSResolver.from_file(jwks_file)
    token = jwt.encode(
        {"sub": "x"}, Ed25519PrivateKey.generate(), algorithm="EdDSA", headers={"kid": "nope"}
    )
    with pytest.raises(InvalidTokenError, match="no matching signing key"):
        resolver.get_signing_key(token)


def test_static_resolver_uses_its_only_key_when_kid_is_missing(jwks_file: Path) -> None:
    resolver = StaticJWKSResolver.from_file(jwks_file)
    token = jwt.encode({"sub": "x"}, Ed25519PrivateKey.generate(), algorithm="EdDSA")
    assert resolver.get_signing_key(token).key_id == "test-key-1"


def test_static_resolver_rejects_malformed_header(jwks_file: Path) -> None:
    with pytest.raises(InvalidTokenError, match="malformed"):
        StaticJWKSResolver.from_file(jwks_file).get_signing_key("not-a-jwt")


def _remote() -> RemoteJWKSResolver:
    return RemoteJWKSResolver(
        "https://auth.example.com/jwks.json", cache_seconds=60, timeout_seconds=1
    )


def _token_with_kid(kid: str) -> str:
    return jwt.encode(
        {"sub": "x"}, Ed25519PrivateKey.generate(), algorithm="EdDSA", headers={"kid": kid}
    )


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (jwt.PyJWKClientConnectionError("down"), SigningKeysUnavailableError),
        (jwt.PyJWKClientError("no key"), InvalidTokenError),
    ],
    ids=["key-server-unreachable", "unknown-key"],
)
def test_remote_resolver_maps_jwks_failures(
    monkeypatch: pytest.MonkeyPatch, raised: Exception, expected: type[Exception]
) -> None:
    """Unreachable key server must not look like a bad token (503, not 401: no forced sign-out)."""
    resolver = _remote()

    def fail(refresh: bool = False) -> None:
        raise raised

    monkeypatch.setattr(resolver._client, "get_signing_keys", fail)
    with pytest.raises(expected):
        resolver.get_signing_key(_token_with_kid("k1"))


def test_remote_resolver_throttles_refreshes_for_unknown_key_ids(
    monkeypatch: pytest.MonkeyPatch, jwks_file: Path
) -> None:
    """Made-up key IDs must not make every request fetch the keys again."""
    resolver = _remote()
    known = PyJWKSet.from_dict(json.loads(jwks_file.read_text(encoding="utf-8"))).keys
    refreshes: list[bool] = []

    def keys(refresh: bool = False) -> list[PyJWK]:
        if refresh:
            refreshes.append(True)
        return known

    monkeypatch.setattr(resolver._client, "get_signing_keys", keys)
    assert resolver.get_signing_key(_token_with_kid("test-key-1")).key_id == "test-key-1"
    for i in range(20):
        with pytest.raises(InvalidTokenError):
            resolver.get_signing_key(_token_with_kid(f"made-up-{i}"))
    assert len(refreshes) == 1  # one refresh (key rotation), then the cool-down holds
