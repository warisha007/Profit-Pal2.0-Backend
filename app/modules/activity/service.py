"""Records sign-ins and active days as accounts use the API, with as few writes as possible."""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.infrastructure.authentication.token_verifier import VerifiedIdentity
from app.modules.activity.models import ActivityDay, LoginEvent
from app.modules.security import service as security
from app.modules.users.models import User

logger = logging.getLogger(__name__)

SEEN_EVERY = timedelta(minutes=5)  # `last_seen_at` is refreshed at most this often
RETENTION_DAYS = 180  # sign-in history (IP address, browser) is kept this long


def record_activity(
    session: Session,
    user: User,
    identity: VerifiedIdentity,
    ip: str | None,
    user_agent: str | None,
) -> None:
    """A new sign-in becomes a login event; the first request of a day marks an active day.

    Never fails the request: activity is useful, not essential.
    """
    now = datetime.now(UTC)
    changed = False
    try:
        signed_in = identity.authenticated_at
        if signed_in is not None and (user.last_login_at is None or signed_in > user.last_login_at):
            session.execute(
                insert(LoginEvent)
                .values(
                    user_id=user.id,
                    signed_in_at=signed_in,
                    method=(identity.sign_in_method or "unknown")[:30],
                    ip=(ip or None) and ip[:64],
                    user_agent=(user_agent or None) and user_agent[:300],
                )
                .on_conflict_do_nothing()
            )
            user.last_login_at = signed_in
            changed = True
            security.check_sign_in(session, user, ip, user_agent)
        seen = user.last_seen_at
        if seen is None or now - seen >= SEEN_EVERY:
            if seen is None or seen.astimezone(UTC).date() != now.date():
                session.execute(
                    insert(ActivityDay)
                    .values(user_id=user.id, day=now.date())
                    .on_conflict_do_nothing()
                )
            user.last_seen_at = now
            changed = True
        if changed:
            session.commit()
    except Exception:
        session.rollback()
        logger.exception("could not record account activity")


def prune(session: Session) -> int:
    """Delete sign-in history older than RETENTION_DAYS; returns how many rows went."""
    cutoff = datetime.now(UTC) - timedelta(days=RETENTION_DAYS)
    result = session.execute(delete(LoginEvent).where(LoginEvent.signed_in_at < cutoff))
    removed: int = getattr(result, "rowcount", 0)
    session.commit()
    return removed
