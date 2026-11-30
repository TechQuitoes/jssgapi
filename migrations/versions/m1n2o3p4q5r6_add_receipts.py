"""add receipt counters and receipts tables

Revision ID: m1n2o3p4q5r6
Revises: l1m2n3o4p5q6
Create Date: 2026-11-30 14:00:00.000000

Adds:
- ``receipt_counters`` table: sequential atomic counter per series (FEE, DON) per FY
- ``receipts`` table: generated and stored receipts linked to payments
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "m1n2o3p4q5r6"
down_revision = "l1m2n3o4p5q6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        text(
            """
            -- 1. receipt_counters table
            CREATE TABLE IF NOT EXISTS receipt_counters (
                id SERIAL PRIMARY KEY,
                series VARCHAR(10) NOT NULL,
                financial_year VARCHAR(9) NOT NULL,
                last_number INTEGER NOT NULL DEFAULT 0,
                CONSTRAINT uq_receipt_counter_series_fy UNIQUE (series, financial_year)
            );

            CREATE INDEX IF NOT EXISTS ix_receipt_counters_series ON receipt_counters (series);
            CREATE INDEX IF NOT EXISTS ix_receipt_counters_fy ON receipt_counters (financial_year);

            -- 2. receipts table
            CREATE TABLE IF NOT EXISTS receipts (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                payment_id UUID NOT NULL REFERENCES payments(id) ON DELETE CASCADE,
                receipt_number VARCHAR(50) NOT NULL,
                receipt_type VARCHAR(20) NOT NULL,
                financial_year VARCHAR(9) NOT NULL,
                payer_name VARCHAR(255),
                payer_phone VARCHAR(30),
                group_id UUID REFERENCES social_groups(id) ON DELETE SET NULL,
                group_name VARCHAR(255),
                member_id UUID REFERENCES members(id) ON DELETE SET NULL,
                order_id VARCHAR(100),
                transaction_id VARCHAR(100),
                amount NUMERIC(12, 2) NOT NULL,
                currency VARCHAR(10) NOT NULL DEFAULT 'INR',
                purpose VARCHAR(255),
                payment_method VARCHAR(50),
                paid_at TIMESTAMPTZ,
                storage_key VARCHAR(500),
                download_url TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                created_by UUID,
                updated_by UUID,
                CONSTRAINT uq_receipt_number UNIQUE (receipt_number),
                CONSTRAINT uq_receipt_payment_id UNIQUE (payment_id)
            );

            CREATE INDEX IF NOT EXISTS ix_receipts_payment_id ON receipts (payment_id);
            CREATE INDEX IF NOT EXISTS ix_receipts_receipt_type ON receipts (receipt_type);
            CREATE INDEX IF NOT EXISTS ix_receipts_financial_year ON receipts (financial_year);
            CREATE INDEX IF NOT EXISTS ix_receipts_group_id ON receipts (group_id);
            CREATE INDEX IF NOT EXISTS ix_receipts_member_id ON receipts (member_id);
            """
        )
    )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        text(
            """
            DROP TABLE IF EXISTS receipts;
            DROP TABLE IF EXISTS receipt_counters;
            """
        )
    )
