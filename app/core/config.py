"""Application settings, loaded from environment variables (and `.env` in development).

Settings are validated once at startup; an invalid configuration stops the application from
booting instead of failing later at request time.
"""

from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import parse_qs, urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_FORBIDDEN_JWT_ALGORITHMS = frozenset({"none", "HS256", "HS384", "HS512"})
_SECURE_SSL_MODES = frozenset({"require", "verify-ca", "verify-full"})


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class StorageBackend(StrEnum):
    NONE = "none"  # attachments disabled (503)
    LOCAL = "local"  # files on local disk; development and tests only
    SUPABASE = "supabase"  # private Supabase Storage bucket


class LogFormat(StrEnum):
    JSON = "json"
    CONSOLE = "console"


def _split_csv(value: object) -> object:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


def _normalize_postgres_url(raw: str) -> str:
    """Supabase hands out `postgresql://` URLs; SQLAlchemy needs the psycopg 3 driver named."""
    for prefix in ("postgres://", "postgresql://"):
        if raw.startswith(prefix):
            return "postgresql+psycopg://" + raw.removeprefix(prefix)
    return raw


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # ── Application ────────────────────────────────────
    environment: Environment = Environment.DEVELOPMENT
    app_version: str = "0.1.0"
    log_level: str | None = None
    log_format: LogFormat | None = None
    docs_enabled: bool | None = None
    cors_allowed_origins: Annotated[list[str], NoDecode] = []
    max_request_body_bytes: int = Field(default=1_048_576, gt=0)

    # ── Rate limiting (per minute; see app/core/rate_limit.py) ──
    rate_limit_enabled: bool | None = None  # default: on, except in tests
    rate_limit_per_ip: int = Field(default=600, gt=0)
    rate_limit_per_user: int = Field(default=300, gt=0)
    rate_limit_heavy: int = Field(default=30, gt=0)  # AI, imports, exports, support

    # ── Database ───────────────────────────────────────
    # DATABASE_URL: connection used by the API (Supabase: the Session pooler string).
    # DATABASE_MIGRATION_URL: optional separate connection for Alembic; defaults to DATABASE_URL.
    database_url: SecretStr
    database_migration_url: SecretStr | None = None
    database_pool_size: int = Field(default=5, ge=1)
    database_max_overflow: int = Field(default=5, ge=0)
    database_pool_timeout_seconds: float = Field(default=10.0, gt=0)
    database_pool_recycle_seconds: int = Field(default=300, gt=0)
    database_connect_timeout_seconds: int = Field(default=10, gt=0)
    database_statement_timeout_ms: int = Field(default=15_000, gt=0)
    health_db_statement_timeout_ms: int = Field(default=2_000, gt=0)

    # ── Authentication (JWTs issued by Supabase Auth) ──
    auth_issuer: str
    auth_audience: str
    auth_jwks_url: str | None = None
    auth_jwks_file: Path | None = None  # local development/test only
    auth_algorithms: Annotated[list[str], NoDecode] = ["EdDSA", "ES256", "RS256"]
    auth_leeway_seconds: int = Field(default=30, ge=0, le=120)
    # Signing keys rarely change, and an unknown key id triggers a refetch anyway, so keep them an
    # hour: a refetch blocks the request that hits it (a slow sign-in).
    auth_jwks_cache_seconds: int = Field(default=3600, gt=0)
    auth_jwks_timeout_seconds: float = Field(default=5.0, gt=0)

    _csv = field_validator(
        "cors_allowed_origins",
        "auth_algorithms",
        "ai_openrouter_models",
        "ai_gemini_models",
        "ai_groq_models",
        "ai_provider_order",
        mode="before",
    )(_split_csv)

    # ── Billing (payment providers) ────────────────────
    # Keys stay here, in the private .env: never in the database, the admin dashboard or the
    # frontend. A provider without its keys is simply unavailable. Card details are entered at
    # the provider's own checkout and never reach ProfitPal.
    billing_return_url: str = "http://localhost:5173/billing"  # where checkout sends people back
    paddle_api_key: SecretStr | None = None
    paddle_webhook_secret: SecretStr | None = None
    paddle_environment: Literal["sandbox", "live"] = "sandbox"
    polar_access_token: SecretStr | None = None
    polar_webhook_secret: SecretStr | None = None
    polar_environment: Literal["sandbox", "production"] = "sandbox"
    billing_sandbox_secret: SecretStr | None = None  # development and tests only

    # ── Attachments ────────────────────────────────────
    storage_backend: StorageBackend = StorageBackend.LOCAL
    storage_local_dir: Path = Path(".storage")
    storage_bucket: str = "attachments"
    supabase_url: str | None = None
    supabase_service_role_key: SecretStr | None = None
    max_upload_bytes: int = Field(default=10 * 1_048_576, gt=0)

    # ── AI quick entry (only for sentences the rule parser can't read) ──
    # Every free model of every provider, tried in AI_PROVIDER_ORDER and then in list order:
    # when one is out of quota or busy, the next answers. A provider without a key is skipped.
    # Providers change which models are free; override the lists in .env when they do.
    # Checked 2026-11-29 (working ones first, fastest first).
    ai_provider_order: Annotated[list[str], NoDecode] = ["groq", "openrouter", "gemini"]
    ai_groq_api_key: SecretStr | None = None
    ai_groq_models: Annotated[list[str], NoDecode] = [
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "qwen/qwen3.8-27b",
    ]
    ai_openrouter_api_key: SecretStr | None = None
    ai_openrouter_models: Annotated[list[str], NoDecode] = [
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "nvidia/nemotron-3.5-super-vl:free",
        "nvidia/nemotron-3.5-lightning:free",
        "google/gemma-4-31b-it:free",
        "google/gemma-4-26b-a4b-it:free",
        "baidu/ernie-5.5-flash-preview:free",
        "particle-ai/particle-1:free",
        "recursive/flint-v1.0:free",
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
        "liquid/lfm-3-1.7b:free",
    ]
    ai_gemini_api_key: SecretStr | None = None
    ai_gemini_models: Annotated[list[str], NoDecode] = [
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-flash-lite-latest",
        "gemini-2.5-flash-lite",
        "gemini-3.5-flash",
        "gemini-flash-latest",
        "gemini-3.8-flash",
    ]
    ai_timeout_seconds: float = Field(default=15.0, gt=0)  # one model
    ai_total_seconds: float = Field(default=45.0, gt=0)  # the whole chain (the user waits)
    ai_cooldown_seconds: int = Field(default=300, ge=0)  # a model out of quota sits out this long
    ai_daily_limit_per_business: int = Field(default=40, ge=0)

    @field_validator("ai_provider_order")
    @classmethod
    def known_providers(cls, value: list[str]) -> list[str]:
        if unknown := set(value) - {"groq", "openrouter", "gemini"}:
            raise ValueError(f"unknown AI providers: {sorted(unknown)}")
        return value

    @field_validator("database_url", "database_migration_url", mode="before")
    @classmethod
    def normalize_database_url(cls, value: object) -> object:
        if isinstance(value, SecretStr):
            value = value.get_secret_value()
        if isinstance(value, str):
            return SecretStr(_normalize_postgres_url(value.strip()))
        return value

    @field_validator("database_url", "database_migration_url")
    @classmethod
    def require_postgres(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value().startswith("postgresql+psycopg://"):
            raise ValueError("must be a PostgreSQL URL (postgresql://...)")
        return value

    @field_validator("auth_algorithms")
    @classmethod
    def only_asymmetric_algorithms(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("at least one algorithm is required")
        if forbidden := _FORBIDDEN_JWT_ALGORITHMS.intersection(value):
            raise ValueError(f"symmetric/unsigned algorithms are not allowed: {sorted(forbidden)}")
        return value

    @model_validator(mode="after")
    def validate_environment_rules(self) -> Self:
        if (self.auth_jwks_url is None) == (self.auth_jwks_file is None):
            raise ValueError("configure exactly one of AUTH_JWKS_URL or AUTH_JWKS_FILE")
        if "*" in self.cors_allowed_origins:
            raise ValueError("CORS_ALLOWED_ORIGINS must list explicit origins, not '*'")
        if self.storage_backend is StorageBackend.SUPABASE and not (
            self.supabase_url and self.supabase_service_role_key
        ):
            raise ValueError("STORAGE_BACKEND=supabase needs SUPABASE_URL and the service role key")

        if self.environment is Environment.PRODUCTION:
            if self.auth_jwks_file is not None:
                raise ValueError("AUTH_JWKS_FILE is for local development only")
            if self.auth_jwks_url and not self.auth_jwks_url.startswith("https://"):
                raise ValueError("AUTH_JWKS_URL must use https in production")
            if not self.cors_allowed_origins:
                raise ValueError("CORS_ALLOWED_ORIGINS is required in production")
            if "billing_return_url" not in self.model_fields_set:
                # Not set: send people back to the app's own billing page, never localhost.
                self.billing_return_url = self.cors_allowed_origins[0].rstrip("/") + "/billing"
            elif not self.billing_return_url.startswith("https://"):
                raise ValueError("BILLING_RETURN_URL must use https in production")
            if self.storage_backend is StorageBackend.LOCAL:
                if "storage_backend" in self.model_fields_set:
                    raise ValueError("STORAGE_BACKEND=local is for development; use supabase")
                # Not chosen: Supabase Storage when its keys are set, otherwise attachments stay
                # off (503) until they are.
                configured = self.supabase_url and self.supabase_service_role_key
                self.storage_backend = (
                    StorageBackend.SUPABASE if configured else StorageBackend.NONE
                )
            if any(not origin.startswith("https://") for origin in self.cors_allowed_origins):
                raise ValueError("production CORS origins must use https")
            for url in (self.database_url, self.database_migration_url):
                if url is not None and _ssl_mode(url) not in _SECURE_SSL_MODES:
                    raise ValueError(
                        "production database URLs must set sslmode=require or stricter"
                    )
        return self

    # ── Derived values ─────────────────────────────────
    @property
    def is_production(self) -> bool:
        return self.environment is Environment.PRODUCTION

    @property
    def effective_log_level(self) -> str:
        if self.log_level:
            return self.log_level.upper()
        return "INFO" if self.environment is not Environment.TEST else "WARNING"

    @property
    def effective_log_format(self) -> LogFormat:
        if self.log_format:
            return self.log_format
        return LogFormat.CONSOLE if self.environment is Environment.DEVELOPMENT else LogFormat.JSON

    @property
    def effective_rate_limit_enabled(self) -> bool:
        if self.rate_limit_enabled is not None:
            return self.rate_limit_enabled
        return self.environment is not Environment.TEST

    @property
    def effective_docs_enabled(self) -> bool:
        return self.docs_enabled if self.docs_enabled is not None else not self.is_production

    @property
    def migration_database_url(self) -> SecretStr:
        return self.database_migration_url or self.database_url


def _ssl_mode(url: SecretStr) -> str | None:
    query = parse_qs(urlsplit(url.get_secret_value()).query)
    return query.get("sslmode", [None])[0]


@lru_cache
def get_settings() -> Settings:
    return Settings()  # required values come from the environment / .env
