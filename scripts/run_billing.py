"""The daily billing job: applies dates that have passed, issues renewal invoices and retries
failed webhooks.

Usage:  python -m scripts.run_billing          (run once a day; webhook retries can run hourly)

- Trials and paid periods that ended become past due (the grace period starts).
- An open invoice is issued 7 days before a paid period ends, for subscriptions that are renewed
  by paying (not cancelling). The customer pays it from their Billing page.
- Failed webhook events whose retry time has come are processed again.
"""

import sys
from datetime import UTC, datetime

import app.infrastructure.database.models  # noqa: F401  - every model, so relationships resolve
from app.core.config import get_settings
from app.infrastructure.database.session import create_db_engine, create_session_factory
from app.modules.billing import service
from app.modules.platform import billing


def main() -> int:
    settings = get_settings()
    today = datetime.now(UTC).date()
    with create_session_factory(create_db_engine(settings))() as session:
        changed = billing.sync(session, today)
        invoices = service.create_renewal_invoices(session, today)
        retried = service.retry_failed(session, settings)
    print(
        f"{changed} subscriptions updated, {invoices} renewal invoices, {retried} webhooks retried."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
