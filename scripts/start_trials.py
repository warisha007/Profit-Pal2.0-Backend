"""Give every business that has no subscription the 15-day free trial, starting today.

    python -m scripts.start_trials            # do it
    python -m scripts.start_trials --dry-run  # only count

New businesses get their trial when they are created; this is for accounts made before that
existed. Safe to run again: a business that already has any subscription is left alone.
"""

import argparse
import sys

from sqlalchemy import select
from sqlalchemy.orm import Session

import app.infrastructure.database.models  # noqa: F401  - every model, so relationships resolve
from app.core.config import get_settings
from app.infrastructure.database.session import create_db_engine, create_session_factory
from app.modules.businesses.models import Business
from app.modules.businesses.service import start_trial
from app.modules.platform.models import Subscription


def start_missing_trials(session: Session, *, dry_run: bool = False) -> int:
    """Starts a trial for each business without a subscription; returns how many."""
    with_subscription = select(Subscription.business_id)
    businesses = session.scalars(
        select(Business).where(Business.id.not_in(with_subscription))
    ).all()
    if dry_run:
        return len(businesses)
    for business in businesses:
        start_trial(session, business)
    session.commit()
    return len(businesses)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    dry_run = parser.parse_args().dry_run
    engine = create_db_engine(get_settings())
    try:
        with create_session_factory(engine)() as session:
            count = start_missing_trials(session, dry_run=dry_run)
    finally:
        engine.dispose()
    print(f"{count} business(es) {'would get' if dry_run else 'got'} a 15-day trial.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
