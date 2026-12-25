"""Engine and session lifecycle.

One engine (and connection pool) per process, created at startup and disposed at shutdown.
One session per request. Services own transaction boundaries and call `commit()`
explicitly; the request dependency only guarantees rollback on error and closing.
"""

from collections.abc import Iterator

from sqlalchemy import Connection, Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings


def create_db_engine(settings: Settings, *, url: str | None = None) -> Engine:
    engine = create_engine(
        url or settings.database_url.get_secret_value(),
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        pool_timeout=settings.database_pool_timeout_seconds,
        # Supabase's pooler (Supavisor) closes idle client connections: check connections
        # before use and recycle them well before they go stale.
        pool_pre_ping=True,
        pool_recycle=settings.database_pool_recycle_seconds,
        connect_args={
            "connect_timeout": settings.database_connect_timeout_seconds,
            # Server-side prepared statements are unsafe behind a transaction-mode pooler
            # (Supavisor on port 6543). Disabled so either pooler mode works.
            "prepare_threshold": None,
        },
    )
    _apply_statement_timeout(engine, settings.database_statement_timeout_ms)
    return engine


def _apply_statement_timeout(engine: Engine, timeout_ms: int) -> None:
    """Bound every transaction's statements.

    `SET LOCAL` is transaction-scoped, so it works behind a transaction-mode pooler where
    session-level settings or startup options would leak or be rejected.
    """

    statement = f"SET LOCAL statement_timeout = {int(timeout_ms)}"

    @event.listens_for(engine, "begin")
    def _set_timeout(connection: Connection) -> None:
        connection.exec_driver_sql(statement)


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    session = factory()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
