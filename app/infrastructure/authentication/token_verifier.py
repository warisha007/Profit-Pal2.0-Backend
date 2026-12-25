"""Verification of access tokens issued by Supabase Auth.

ProfitPal never stores passwords. Sign-up, sign-in, password resets and email verification
happen at Supabase Auth, which issues asymmetrically signed JWTs (JWT signing keys). This
module verifies them: signature against the project's published keys (JWKS), algorithm
allow-list, expiry, not-before, issuer and audience.

Supabase claim layout: `sub` (user UUID), `email`, `is_anonymous`, and the profile in
`user_metadata` (e.g. `full_name` captured at sign-up).
"""

import json
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import jwt
from jwt import PyJWK, PyJWKClient, PyJWKSet

from app.core.config import Settings

_REQUIRED_CLAIMS = ("exp", "iat", "iss", "aud", "sub")


class InvalidTokenError(Exception):
    """The token is malformed, expired, or fails signature/claim validation."""


class SigningKeysUnavailableError(Exception):
    """The identity provider's signing keys could not be fetched."""


@dataclass(frozen=True, slots=True)
class VerifiedIdentity:
    """Identity asserted by a token that passed verification."""

    subject: str
    email: str | None
    name: str | None
    # When the person last proved who they are (password, magic link, MFA...), from Supabase's
    # `amr` claim. Refreshing a session doesn't change it, so it's used for re-sign-in checks.
    authenticated_at: datetime | None = None
    sign_in_method: str | None = None  # e.g. password, otp, oauth
    # Whether the provider says the person confirmed this email address.
    email_verified: bool = False


class SigningKeyResolver(Protocol):
    def get_signing_key(self, token: str) -> PyJWK: ...


class RemoteJWKSResolver:
    """Fetches and caches the provider's JWKS; an unknown key ID triggers a refresh (key rotation).

    Refreshes for unknown key IDs are throttled: otherwise anyone could send tokens with made-up
    key IDs and make every request fetch the keys from Supabase (slow for everyone, and an easy
    way to hammer the provider).
    """

    REFRESH_COOLDOWN_SECONDS = 30.0

    def __init__(self, url: str, *, cache_seconds: int, timeout_seconds: float) -> None:
        self._client = PyJWKClient(
            url, cache_keys=True, lifespan=cache_seconds, timeout=int(max(1, timeout_seconds))
        )
        self._last_forced_refresh = -self.REFRESH_COOLDOWN_SECONDS
        self._lock = threading.Lock()

    def get_signing_key(self, token: str) -> PyJWK:
        try:
            key_id = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError as exc:
            raise InvalidTokenError("malformed token header") from exc
        try:
            key = _match(self._client.get_signing_keys(), key_id)
            if key is None:
                with self._lock:
                    now = time.monotonic()
                    if now - self._last_forced_refresh >= self.REFRESH_COOLDOWN_SECONDS:
                        self._last_forced_refresh = now
                        key = _match(self._client.get_signing_keys(refresh=True), key_id)
        except jwt.PyJWKClientConnectionError as exc:
            raise SigningKeysUnavailableError from exc
        except jwt.PyJWTError as exc:
            raise InvalidTokenError("no matching signing key") from exc
        if key is None:
            raise InvalidTokenError("no matching signing key")
        return key


def _match(keys: list[PyJWK], key_id: str | None) -> PyJWK | None:
    if key_id is None:
        return keys[0] if len(keys) == 1 else None
    return next((key for key in keys if key.key_id == key_id), None)


class StaticJWKSResolver:
    """Resolves keys from a fixed JWKS document (local development and tests)."""

    def __init__(self, jwks: dict[str, Any]) -> None:
        self._keys = {key.key_id: key for key in PyJWKSet.from_dict(jwks).keys}

    @classmethod
    def from_file(cls, path: Path) -> StaticJWKSResolver:
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def get_signing_key(self, token: str) -> PyJWK:
        try:
            key_id = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError as exc:
            raise InvalidTokenError("malformed token header") from exc
        if key_id is None and len(self._keys) == 1:
            return next(iter(self._keys.values()))
        if key_id not in self._keys:
            raise InvalidTokenError("no matching signing key")
        return self._keys[key_id]


class TokenVerifier:
    def __init__(
        self,
        resolver: SigningKeyResolver,
        *,
        issuer: str,
        audience: str,
        algorithms: list[str],
        leeway_seconds: int,
    ) -> None:
        self._resolver = resolver
        self._issuer = issuer
        self._audience = audience
        self._algorithms = list(algorithms)
        self._leeway = leeway_seconds

    def verify(self, token: str) -> VerifiedIdentity:
        try:
            algorithm = jwt.get_unverified_header(token).get("alg")
        except jwt.PyJWTError as exc:
            raise InvalidTokenError("malformed token") from exc
        # Reject before key lookup: prevents algorithm-confusion and "none" tokens.
        if algorithm not in self._algorithms:
            raise InvalidTokenError("algorithm not allowed")

        signing_key = self._resolver.get_signing_key(token)
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key=signing_key.key,
                algorithms=[algorithm],
                audience=self._audience,
                issuer=self._issuer,
                leeway=self._leeway,
                options={"require": list(_REQUIRED_CLAIMS)},
            )
        except jwt.PyJWTError as exc:
            raise InvalidTokenError(type(exc).__name__) from exc

        subject = claims["sub"]
        if not isinstance(subject, str) or not subject.strip():
            raise InvalidTokenError("invalid subject")
        # ProfitPal accounts are email accounts; Supabase anonymous sign-ins are not accepted.
        if claims.get("is_anonymous") is True:
            raise InvalidTokenError("anonymous sessions are not allowed")
        return VerifiedIdentity(
            subject=subject,
            email=_optional_str(claims.get("email")),
            name=_display_name(claims),
            authenticated_at=_authenticated_at(claims),
            sign_in_method=_sign_in_method(claims),
            email_verified=_email_verified(claims),
        )


def _email_verified(claims: dict[str, Any]) -> bool:
    metadata = claims.get("user_metadata")
    return claims.get("email_verified") is True or (
        isinstance(metadata, dict) and metadata.get("email_verified") is True
    )


def _amr(claims: dict[str, Any]) -> list[dict[str, Any]]:
    methods = claims.get("amr")
    return [
        m
        for m in (methods if isinstance(methods, list) else [])
        if isinstance(m, dict) and isinstance(m.get("timestamp"), int)
    ]


def _authenticated_at(claims: dict[str, Any]) -> datetime | None:
    stamps = [m["timestamp"] for m in _amr(claims)]
    return datetime.fromtimestamp(max(stamps), UTC) if stamps else None


def _sign_in_method(claims: dict[str, Any]) -> str | None:
    methods = _amr(claims)
    if not methods:
        return None
    return _optional_str(max(methods, key=lambda m: m["timestamp"]).get("method"))


def _display_name(claims: dict[str, Any]) -> str | None:
    metadata = claims.get("user_metadata")
    if isinstance(metadata, dict):
        for key in ("full_name", "name"):
            if name := _optional_str(metadata.get(key)):
                return name
    return _optional_str(claims.get("name"))


def _optional_str(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def build_token_verifier(settings: Settings) -> TokenVerifier:
    resolver: SigningKeyResolver
    if settings.auth_jwks_url:
        resolver = RemoteJWKSResolver(
            settings.auth_jwks_url,
            cache_seconds=settings.auth_jwks_cache_seconds,
            timeout_seconds=settings.auth_jwks_timeout_seconds,
        )
    else:
        assert settings.auth_jwks_file is not None  # noqa: S101 - guaranteed by Settings validation
        resolver = StaticJWKSResolver.from_file(settings.auth_jwks_file)
    return TokenVerifier(
        resolver,
        issuer=settings.auth_issuer,
        audience=settings.auth_audience,
        algorithms=settings.auth_algorithms,
        leeway_seconds=settings.auth_leeway_seconds,
    )
