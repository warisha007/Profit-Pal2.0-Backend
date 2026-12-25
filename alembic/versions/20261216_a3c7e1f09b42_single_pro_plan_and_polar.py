"""One Pro plan ($20 a month, 15-day trial), 30 AI credits a day on Free, Polar replaces Safepay

Revision ID: a3c7e1f09b42
Revises: 2f552e7f5fcb
Create Date: 2026-12-16 00:00:00.000000

"""
import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'a3c7e1f09b42'
down_revision: str | None = '2f552e7f5fcb'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FREE_FEATURES = ["Profit tracking", "Alerts", "Imports", "30 AI credits a day"]
PRO_FEATURES = ["Everything in Free", "Scenarios and budgets", "Sales orders", "AI assistant with no daily limit", "Unlimited reports"]


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(sa.text(
        "UPDATE plans SET monthly_price = 20, yearly_price = NULL, currency = 'USD', trial_days = 15, "
        "features = CAST(:f AS jsonb) WHERE code = 'pro'"
    ), {"f": json.dumps(PRO_FEATURES)})
    conn.execute(sa.text("UPDATE plans SET features = CAST(:f AS jsonb) WHERE code = 'free'"), {"f": json.dumps(FREE_FEATURES)})
    conn.execute(sa.text("UPDATE plans SET active = false WHERE code NOT IN ('free', 'pro')"))
    # Free: 30 AI credits a day. Pro: no AI limit.
    conn.execute(sa.text(
        "UPDATE plan_features SET enabled = true, \"limit\" = 30 WHERE key = 'ai_credits' "
        "AND plan_id = (SELECT id FROM plans WHERE code = 'free')"
    ))
    conn.execute(sa.text(
        "UPDATE plan_features SET enabled = true, \"limit\" = NULL WHERE key = 'ai_credits' "
        "AND plan_id = (SELECT id FROM plans WHERE code = 'pro')"
    ))
    conn.execute(sa.text("DELETE FROM payment_providers WHERE code = 'safepay'"))
    conn.execute(sa.text(
        "INSERT INTO payment_providers (code, enabled) SELECT 'polar', false "
        "WHERE NOT EXISTS (SELECT 1 FROM payment_providers WHERE code = 'polar')"
    ))


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(sa.text("DELETE FROM payment_providers WHERE code = 'polar'"))
    conn.execute(sa.text(
        "INSERT INTO payment_providers (code, enabled) SELECT 'safepay', false "
        "WHERE NOT EXISTS (SELECT 1 FROM payment_providers WHERE code = 'safepay')"
    ))
    conn.execute(sa.text(
        "UPDATE plans SET monthly_price = 2500, yearly_price = 24000, currency = 'PKR', trial_days = 14 WHERE code = 'pro'"
    ))
