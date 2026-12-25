"""Delete sign-in history (IP address, browser) older than the retention period.

Usage:  python -m scripts.prune_activity       (run daily, e.g. with the alert evaluation job)
"""

import sys

import app.infrastructure.database.models  # noqa: F401  - every model, so relationships resolve
from app.core.config import get_settings
from app.infrastructure.database.session import create_db_engine, create_session_factory
from app.modules.activity.service import RETENTION_DAYS, prune


def main() -> int:
    session = create_session_factory(create_db_engine(get_settings()))()
    removed = prune(session)
    print(f"Removed {removed} sign-ins older than {RETENTION_DAYS} days.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
