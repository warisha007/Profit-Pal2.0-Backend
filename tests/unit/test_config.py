from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import Environment, LogFormat, Settings, StorageBackend
from tests.conftest import SettingsFactory

PROD_DB = (
    "postgresql://postgres.ref:p@aws-0-region.pooler.supabase.com:5432/postgres?sslmode=require"
)


def _production(settings_factory: SettingsFactory, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": Environment.PRODUCTION,
        "database_url": PROD_DB,
        "auth_jwks_file": None,
        "auth_jwks_url": "https://auth.example.com/.well-known/jwks.json",
        "cors_allowed_origins": ["https://app.profitpal.example"],
        **overrides,
    }
    return settings_factory(**values)


@pytest.mark.parametrize("scheme", ["postgres://", "postgresql://", "postgresql+psycopg://"])
def test_database_url_normalized_to_psycopg(settings_factory: SettingsFactory, scheme: str) -> None:
    settings = settings_factory(database_url=f"{scheme}u:p@localhost/db_test")
    assert settings.database_url.get_secret_value() == "postgresql+psycopg://u:p@localhost/db_test"


def test_non_postgres_database_rejected(settings_factory: SettingsFactory) -> None:
    with pytest.raises(ValidationError, match="PostgreSQL"):
        settings_factory(database_url="sqlite:///local.db")


def test_secrets_hidden_from_repr(settings_factory: SettingsFactory) -> None:
    settings = settings_factory(database_url="postgresql://u:topsecret@localhost/db_test")
    assert "topsecret" not in repr(settings)
    assert "topsecret" not in str(settings.model_dump())


def test_migration_url_falls_back_to_database_url(settings_factory: SettingsFactory) -> None:
    settings = settings_factory()
    assert settings.migration_database_url == settings.database_url


def test_csv_environment_values_are_split(settings_factory: SettingsFactory) -> None:
    settings = settings_factory(cors_allowed_origins="http://a.test, http://b.test")
    assert settings.cors_allowed_origins == ["http://a.test", "http://b.test"]


def test_wildcard_cors_rejected(settings_factory: SettingsFactory) -> None:
    with pytest.raises(ValidationError, match="explicit origins"):
        settings_factory(cors_allowed_origins=["*"])


@pytest.mark.parametrize("algorithm", ["HS256", "none"])
def test_symmetric_or_unsigned_jwt_algorithms_rejected(
    settings_factory: SettingsFactory, algorithm: str
) -> None:
    with pytest.raises(ValidationError, match="not allowed"):
        settings_factory(auth_algorithms=["EdDSA", algorithm])


def test_exactly_one_key_source_required(settings_factory: SettingsFactory) -> None:
    with pytest.raises(ValidationError, match="exactly one"):
        settings_factory(auth_jwks_url="https://auth.example.com/jwks.json")
    with pytest.raises(ValidationError, match="exactly one"):
        settings_factory(auth_jwks_file=None)


def test_valid_production_settings(settings_factory: SettingsFactory) -> None:
    settings = _production(settings_factory)
    assert settings.is_production
    assert settings.effective_docs_enabled is False
    assert settings.effective_log_format is LogFormat.JSON
    assert settings.effective_log_level == "INFO"
    # Checkout sends people back to the app itself, never to a development address.
    assert settings.billing_return_url == "https://app.profitpal.example/billing"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"database_url": "postgresql://u:p@host/db"}, "sslmode"),
        ({"database_migration_url": "postgresql://u:p@host/db?sslmode=disable"}, "sslmode"),
        ({"auth_jwks_url": "http://auth.example.com/jwks.json"}, "https"),
        ({"cors_allowed_origins": []}, "CORS_ALLOWED_ORIGINS is required"),
        ({"cors_allowed_origins": ["http://app.example"]}, "https"),
        ({"billing_return_url": "http://localhost:5173/billing"}, "BILLING_RETURN_URL"),
    ],
)
def test_production_rules(
    settings_factory: SettingsFactory, overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        _production(settings_factory, **overrides)


def test_dev_key_file_forbidden_in_production(
    settings_factory: SettingsFactory, tmp_path: Any
) -> None:
    with pytest.raises(ValidationError):
        _production(settings_factory, auth_jwks_url=None, auth_jwks_file=tmp_path / "jwks.json")


def test_production_storage_follows_the_supabase_keys(settings_factory: SettingsFactory) -> None:
    assert _production(settings_factory).storage_backend is StorageBackend.NONE
    configured = _production(
        settings_factory,
        supabase_url="https://ref.supabase.co",
        supabase_service_role_key="sb_secret_x",
    )
    assert configured.storage_backend is StorageBackend.SUPABASE
