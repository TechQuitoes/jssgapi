"""add guest_advertisement_plans and guest advertisement tracking columns

Revision ID: p1q2r3s4t5u6
Revises: o1p2q3r4s5t6
Create Date: 2026-12-04 17:20:00.000000
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "p1q2r3s4t5u6"
down_revision = "o1p2q3r4s5t6"
branch_labels = None
depends_on = None

GUEST_PLAN_FK = "fk_advertisements_guest_plan_id"
GUEST_PLAN_IDX = "ix_advertisements_guest_plan_id"
ADVERTISER_TYPE_IDX = "ix_advertisements_advertiser_type"


def upgrade() -> None:
    conn = op.get_bind()

    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS guest_advertisement_plans (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                label VARCHAR(80) NOT NULL,
                description TEXT,
                duration_type VARCHAR(10) NOT NULL DEFAULT 'MONTHS',
                duration_value INTEGER NOT NULL DEFAULT 1,
                months INTEGER NOT NULL DEFAULT 1,
                price NUMERIC(12, 2) NOT NULL DEFAULT 0,
                currency VARCHAR(10) NOT NULL DEFAULT 'INR',
                sort_order INTEGER NOT NULL DEFAULT 0,
                is_active BOOLEAN NOT NULL DEFAULT true,
                is_default BOOLEAN NOT NULL DEFAULT false,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                created_by UUID,
                updated_by UUID
            )
            """
        )
    )

    conn.execute(
        text(
            """
            INSERT INTO guest_advertisement_plans
                (label, description, duration_type, duration_value, months, price, currency, sort_order, is_active, is_default)
            SELECT v.label, v.description, v.duration_type, v.duration_value, v.months, v.price, v.currency, v.sort_order, v.is_active, v.is_default
            FROM (
                VALUES
                    ('1 Month', '1 Month guest advertisement plan', 'MONTHS', 1, 1, 1000.00, 'INR', 1, true, true),
                    ('2 Months', '2 Months guest advertisement plan', 'MONTHS', 2, 2, 1800.00, 'INR', 2, true, false),
                    ('3 Months', '3 Months guest advertisement plan', 'MONTHS', 3, 3, 2500.00, 'INR', 3, true, false)
            ) AS v(label, description, duration_type, duration_value, months, price, currency, sort_order, is_active, is_default)
            WHERE NOT EXISTS (SELECT 1 FROM guest_advertisement_plans)
            """
        )
    )

    conn.execute(
        text(
            """
            ALTER TABLE advertisements
                ADD COLUMN IF NOT EXISTS advertiser_type VARCHAR(20) NOT NULL DEFAULT 'GROUP',
                ADD COLUMN IF NOT EXISTS guest_plan_id UUID,
                ADD COLUMN IF NOT EXISTS guest_plan_label VARCHAR(80),
                ADD COLUMN IF NOT EXISTS submitted_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS admin_notes TEXT
            """
        )
    )

    fk_exists = conn.execute(
        text("SELECT 1 FROM pg_constraint WHERE conname = :name"),
        {"name": GUEST_PLAN_FK},
    ).scalar_one_or_none()
    if fk_exists is None:
        conn.execute(
            text(
                f"ALTER TABLE advertisements ADD CONSTRAINT {GUEST_PLAN_FK} "
                "FOREIGN KEY (guest_plan_id) "
                "REFERENCES guest_advertisement_plans(id) "
                "ON DELETE SET NULL"
            )
        )

    conn.execute(
        text(
            f"CREATE INDEX IF NOT EXISTS {GUEST_PLAN_IDX} "
            "ON advertisements (guest_plan_id)"
        )
    )
    conn.execute(
        text(
            f"CREATE INDEX IF NOT EXISTS {ADVERTISER_TYPE_IDX} "
            "ON advertisements (advertiser_type)"
        )
    )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(text(f"DROP INDEX IF EXISTS {ADVERTISER_TYPE_IDX}"))
    conn.execute(text(f"DROP INDEX IF EXISTS {GUEST_PLAN_IDX}"))
    conn.execute(
        text(f"ALTER TABLE advertisements DROP CONSTRAINT IF EXISTS {GUEST_PLAN_FK}")
    )
    conn.execute(
        text(
            """
            ALTER TABLE advertisements
                DROP COLUMN IF EXISTS admin_notes,
                DROP COLUMN IF EXISTS submitted_at,
                DROP COLUMN IF EXISTS guest_plan_label,
                DROP COLUMN IF EXISTS guest_plan_id,
                DROP COLUMN IF EXISTS advertiser_type
            """
        )
    )
    conn.execute(text("DROP TABLE IF EXISTS guest_advertisement_plans"))
