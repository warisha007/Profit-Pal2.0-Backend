"""Assign the platform super admin role (Release A allows exactly one).

    python -m scripts.set_super_admin --email owner@example.com

The account must already exist (it is created the first time that person signs in).
There is deliberately no API endpoint for this.
"""

import argparse
import sys

from sqlalchemy import select

import app.infrastructure.database.models  # noqa: F401  - every model, so relationships resolve
from app.core.config import get_settings
from app.infrastructure.database.session import create_db_engine, create_session_factory
from app.modules.users.models import PlatformRole, User


def assign_super_admin(email: str) -> int:
    settings = get_settings()
    engine = create_db_engine(settings)
    try:
        with create_session_factory(engine)() as session:
            user = session.scalar(select(User).where(User.email == email.strip().lower()))
            if user is None:
                print(f"No account for {email}. The user must sign in once first.", file=sys.stderr)
                return 1
            current = session.scalar(
                select(User).where(User.platform_role == PlatformRole.SUPER_ADMIN)
            )
            if current is not None and current.id != user.id:
                print(
                    f"{current.email} is already the super admin (only one allowed).",
                    file=sys.stderr,
                )
                return 1
            user.platform_role = PlatformRole.SUPER_ADMIN
            session.commit()
    finally:
        engine.dispose()
    print(f"{email} is now the super admin.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", required=True)
    return assign_super_admin(parser.parse_args().email)


if __name__ == "__main__":
    sys.exit(main())
