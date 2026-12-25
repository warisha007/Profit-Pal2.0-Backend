"""Scheduled job: evaluates the alert rules for every set-up business.

Run from the backend directory, e.g. hourly: python -m scripts.evaluate_alerts
"""

from sqlalchemy import select

from app.core.config import get_settings
from app.infrastructure.database.session import create_db_engine, create_session_factory
from app.modules.alerts import service
from app.modules.businesses.models import Business, BusinessProfile


def main() -> None:
    engine = create_db_engine(get_settings())
    sessions = create_session_factory(engine)
    with sessions() as session:
        ids = list(session.scalars(select(Business.id).join(BusinessProfile)))
    failed = 0
    for business_id in ids:
        with sessions() as session:
            try:
                service.run(session, session.get_one(Business, business_id))
            except Exception as exc:  # noqa: BLE001 - one business must not stop the others
                failed += 1
                print(f"{business_id}: {type(exc).__name__}")
    print(f"evaluated {len(ids) - failed} of {len(ids)} businesses")


if __name__ == "__main__":
    main()
