"""Remove test accounts (emails ending in @example.com) and their businesses from a dev database.

Usage:  python -m scripts.remove_test_accounts            (shows what would go)
        python -m scripts.remove_test_accounts --yes      (deletes it, in one transaction)

Real accounts are never touched. Refuses to run in production.
"""

# ruff: noqa: S608 - queries are built only from constants here and table names read from Postgres
import argparse
import sys

from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError

import app.infrastructure.database.models  # noqa: F401  - every model, so relationships resolve
from app.core.config import get_settings
from app.infrastructure.database.session import create_db_engine

TEST_USERS = "select id from users where email like '%@example.com'"
TEST_BIZ = f"select id from businesses where owner_user_id in ({TEST_USERS})"


def _columns(conn: Connection, column: str) -> list[str]:
    rows = conn.execute(
        text(
            "select table_name from information_schema.columns "
            "where table_schema = 'public' and column_name = :c and table_name <> 'businesses'"
        ),
        {"c": column},
    )
    return list(rows.scalars())


def _user_references(conn: Connection) -> list[tuple[str, str]]:
    """(table, column) for every foreign key that points at users.id."""
    rows = conn.execute(
        text(
            "select c.conrelid::regclass::text, a.attname from pg_constraint c "
            "join pg_attribute a on a.attrelid = c.conrelid and a.attnum = any(c.conkey) "
            "where c.contype = 'f' and c.confrelid = 'users'::regclass "
            "and c.conrelid <> 'businesses'::regclass"
        )
    )
    return [(t, col) for t, col in rows.tuples()]


def _delete_in_order(conn: Connection, targets: list[tuple[str, str, str]]) -> None:
    # Records point at each other (transactions -> sales orders): retry until the order works.
    pending = list(targets)
    for _ in range(len(targets) + 1):
        left = []
        for table, column, ids in pending:
            savepoint = conn.begin_nested()
            try:
                conn.execute(text(f"delete from {table} where {column} in ({ids})"))
                savepoint.commit()
            except IntegrityError:
                savepoint.rollback()
                left.append((table, column, ids))
        pending = left
        if not pending:
            return
    raise SystemExit(f"Could not clear: {[t for t, _, _ in pending]}. Nothing was deleted.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--yes", action="store_true", help="actually delete")
    args = parser.parse_args()
    settings = get_settings()
    if settings.environment.value == "production":
        print("Refusing: this is a production database.")
        return 1
    engine = create_db_engine(settings)
    with engine.begin() as conn:  # one transaction: all or nothing
        users = conn.execute(text(f"select count(*) from ({TEST_USERS}) u")).scalar_one()
        businesses = conn.execute(text(f"select count(*) from ({TEST_BIZ}) b")).scalar_one()
        print(f"Test accounts: {users} users, {businesses} businesses (@example.com emails).")
        if not args.yes:
            print("Nothing deleted. Run again with --yes to delete them.")
            return 0
        # Every row belonging to a test business, then every row pointing at a test user
        # (audit entries, support sessions, ...), then the businesses and users themselves.
        targets = [(t, "business_id", TEST_BIZ) for t in _columns(conn, "business_id")]
        targets += [(t, c, TEST_USERS) for t, c in _user_references(conn)]
        targets += [("businesses", "id", TEST_BIZ), ("users", "id", TEST_USERS)]
        _delete_in_order(conn, targets)
        print(f"Deleted {businesses} businesses and {users} users.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
