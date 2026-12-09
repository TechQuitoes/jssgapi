"""add token_version to users for role-change token invalidation

Revision ID: s1t2u3v4w5x6
Revises: r1s2t3u4v5w6
Create Date: 2026-12-09 18:30:00.000000
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "s1t2u3v4w5x6"
down_revision = "r1s2t3u4v5w6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        text(
            "ALTER TABLE users "
            "ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 1"
        )
    )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("ALTER TABLE users DROP COLUMN IF EXISTS token_version"))
