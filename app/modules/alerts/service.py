"""Evaluates the alert rules for a business and keeps one alert per finding: a finding seen
again updates its alert, a dismissed one stays dismissed, one no longer true is resolved."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.modules.alerts.models import Alert, AlertFeedback, AlertRule, AlertRun, AlertStatus
from app.modules.alerts.rules import RULES, Context, evaluate
from app.modules.businesses.models import Business
from app.modules.businesses.service import require_profile
from app.modules.transactions import recurring
from app.modules.transactions.service import business_today

STALE_AFTER = timedelta(minutes=15)


def settings(session: Session, business: Business) -> dict[str, tuple[bool, Decimal]]:
    """Rule key -> (enabled, threshold), defaults filled in."""
    saved = {
        r.rule_key: (r.enabled, r.threshold)
        for r in session.scalars(select(AlertRule).where(AlertRule.business_id == business.id))
    }
    return {key: saved.get(key, (True, spec.default)) for key, spec in RULES.items()}


def run(session: Session, business: Business) -> list[str]:
    """Evaluates every enabled rule now; returns the rules held back by the data."""
    recurring.catch_up(session, business)
    rules = settings(session, business)
    context = Context(
        session=session,
        business=business,
        today=business_today(business),
        currency=require_profile(business).base_currency,
        thresholds={key: threshold for key, (_, threshold) in rules.items()},
    )
    findings = evaluate(context, {key for key, (enabled, _) in rules.items() if enabled})
    now = datetime.now(UTC)
    existing = {
        a.fingerprint: a
        for a in session.scalars(select(Alert).where(Alert.business_id == business.id))
    }
    seen = set()
    for finding in findings:
        seen.add(finding.fingerprint)
        values = {
            "rule_key": finding.rule_key,
            "severity": finding.severity,
            "title": finding.title,
            "metric": finding.metric,
            "comparison": finding.comparison,
            "compared_from": finding.compared_from,
            "compared_to": finding.compared_to,
            "evidence": finding.evidence,
            "next_step": finding.next_step,
            "next_step_link": finding.next_step_link,
            "last_seen_at": now,
        }
        alert = existing.get(finding.fingerprint)
        if alert is None:
            session.add(
                Alert(
                    business_id=business.id,
                    fingerprint=finding.fingerprint,
                    status=AlertStatus.ACTIVE,
                    **values,
                )
            )
            continue
        for name, value in values.items():
            setattr(alert, name, value)
        if alert.status is AlertStatus.RESOLVED:
            alert.status = AlertStatus.ACTIVE  # true again
    for fingerprint, alert in existing.items():
        if fingerprint not in seen and alert.status is AlertStatus.ACTIVE:
            alert.status = AlertStatus.RESOLVED
    session.execute(
        insert(AlertRun)
        .values(business_id=business.id, evaluated_at=now)
        .on_conflict_do_update(index_elements=["business_id"], set_={"evaluated_at": now})
    )
    session.commit()
    return context.held_back


def run_if_stale(session: Session, business: Business) -> None:
    last = session.scalar(select(AlertRun.evaluated_at).where(AlertRun.business_id == business.id))
    if last is None or datetime.now(UTC) - last > STALE_AFTER:
        run(session, business)


def trust(session: Session, business: Business) -> tuple[int, int]:
    """(useful, answered) feedback for the business's alerts."""
    useful, answered = session.execute(
        select(func.count().filter(AlertFeedback.useful), func.count()).where(
            AlertFeedback.business_id == business.id
        )
    ).one()
    return useful or 0, answered or 0
