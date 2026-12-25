"""Delete a workspace whose deletion request has passed its 7-day cooling-off period.

    python -m scripts.delete_workspace --list                       # due requests
    python -m scripts.delete_workspace --business-id <uuid> --yes   # delete one

Run by the super admin (see PRIVACY.md). Deletes every record of the business and its
attachment files. The owner's account and sign-in are kept.
"""

import argparse
import sys
import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.config import get_settings
from app.infrastructure.database.session import create_db_engine, create_session_factory
from app.infrastructure.storage import build_storage
from app.modules.businesses.models import Business
from app.modules.privacy.models import DeletionRequest, DeletionStatus
from app.modules.privacy.service import delete_workspace


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="show requests that are due")
    parser.add_argument("--business-id", type=uuid.UUID)
    parser.add_argument("--yes", action="store_true", help="confirm the deletion")
    args = parser.parse_args()

    settings = get_settings()
    engine = create_db_engine(settings)
    now = datetime.now(UTC)
    try:
        with create_session_factory(engine)() as session:
            if args.list:
                due = session.execute(
                    select(Business.id, Business.name, DeletionRequest.delete_after)
                    .join(DeletionRequest, DeletionRequest.business_id == Business.id)
                    .where(
                        DeletionRequest.status == DeletionStatus.PENDING,
                        DeletionRequest.delete_after <= now,
                    )
                )
                for business_id, name, delete_after in due:
                    print(f"{business_id}  {name}  (due since {delete_after:%Y-%m-%d})")
                return 0
            if args.business_id is None or not args.yes:
                print("Give --business-id and --yes to delete (see --list).", file=sys.stderr)
                return 1
            try:
                deleted = delete_workspace(
                    session, build_storage(settings), args.business_id, now=now
                )
            except ValueError as error:
                print(f"Not deleted: {error}.", file=sys.stderr)
                return 1
    finally:
        engine.dispose()
    for table, count in deleted.items():
        print(f"{table}: {count}")
    print("Workspace deleted.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
