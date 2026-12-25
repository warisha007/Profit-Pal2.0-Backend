import logging

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)


def database_is_reachable(engine: Engine, *, statement_timeout_ms: int) -> bool:
    """Run a trivial query through the real connection pool."""
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql(f"SET LOCAL statement_timeout = {int(statement_timeout_ms)}")
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        # Only the error class is logged: driver messages can include host and user names.
        logger.warning("database health check failed", extra={"error_type": type(exc).__name__})
        return False
    return True
