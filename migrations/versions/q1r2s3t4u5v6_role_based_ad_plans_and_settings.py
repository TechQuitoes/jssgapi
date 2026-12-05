"""add role-based advertisement plans, app_settings table, and ad payment_mode

Revision ID: q1r2s3t4u5v6
Revises: p1q2r3s4t5u6
Create Date: 2026-12-05 14:15:00.000000
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "q1r2s3t4u5v6"
down_revision = "p1q2r3s4t5u6"
branch_labels = None
depends_on = None

ROLE_IDX = "ix_advertisement_subscription_plans_target_role"


def upgrade() -> None:
    conn = op.get_bind()

    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key VARCHAR(100) PRIMARY KEY,
                value JSONB NOT NULL DEFAULT '{}'::jsonb,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
    )

    conn.execute(
        text(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES (
                'advertisement_settings',
                '{"payment_mode": "TEST_BYPASS", "require_approval": true}'::jsonb,
                now()
            )
            ON CONFLICT (key) DO NOTHING
            """
        )
    )

    conn.execute(
        text(
            """
            ALTER TABLE advertisement_subscription_plans
                DROP CONSTRAINT IF EXISTS advertisement_subscription_plans_months_key
            """
        )
    )
    conn.execute(
        text(
            """
            ALTER TABLE advertisement_subscription_plans
                DROP CONSTRAINT IF EXISTS uq_advertisement_subscription_plans_months
            """
        )
    )
    conn.execute(
        text(
            """
            ALTER TABLE advertisement_subscription_plans
                ALTER COLUMN label TYPE VARCHAR(80)
            """
        )
    )
    conn.execute(
        text(
            """
            ALTER TABLE advertisement_subscription_plans
                ADD COLUMN IF NOT EXISTS target_role VARCHAR(30) NOT NULL DEFAULT 'ALL',
                ADD COLUMN IF NOT EXISTS duration_type VARCHAR(10) NOT NULL DEFAULT 'MONTHS',
                ADD COLUMN IF NOT EXISTS duration_value INTEGER NOT NULL DEFAULT 1,
                ADD COLUMN IF NOT EXISTS sort_order INTEGER NOT NULL DEFAULT 0
            """
        )
    )
    conn.execute(
        text(
            """
            UPDATE advertisement_subscription_plans
               SET duration_value = months,
                   sort_order = CASE WHEN sort_order = 0 THEN months ELSE sort_order END
             WHERE duration_value = 1 AND months <> 1
            """
        )
    )
    conn.execute(
        text(
            f"CREATE INDEX IF NOT EXISTS {ROLE_IDX} "
            "ON advertisement_subscription_plans (target_role)"
        )
    )

    conn.execute(
        text(
            """
            ALTER TABLE advertisements
                ADD COLUMN IF NOT EXISTS payment_mode VARCHAR(20)
            """
        )
    )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        text(
            """
            ALTER TABLE advertisements
                DROP COLUMN IF EXISTS payment_mode
            """
        )
    )
    conn.execute(text(f"DROP INDEX IF EXISTS {ROLE_IDX}"))
    conn.execute(
        text(
            """
            ALTER TABLE advertisement_subscription_plans
                DROP COLUMN IF EXISTS sort_order,
                DROP COLUMN IF EXISTS duration_value,
                DROP COLUMN IF EXISTS duration_type,
                DROP COLUMN IF EXISTS target_role
            """
        )
    )
