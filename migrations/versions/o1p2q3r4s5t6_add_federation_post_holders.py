"""add federation_post_holders and federation_post_holder_members tables

Revision ID: o1p2q3r4s5t6
Revises: n1o2p3q4r5s6
Create Date: 2026-12-04 15:00:00.000000
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "o1p2q3r4s5t6"
down_revision = "n1o2p3q4r5s6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS federation_post_holders (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                name VARCHAR(255) NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0,
                is_active BOOLEAN NOT NULL DEFAULT true,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                created_by UUID,
                updated_by UUID,
                is_deleted BOOLEAN NOT NULL DEFAULT false,
                deleted_at TIMESTAMPTZ
            );

            CREATE INDEX IF NOT EXISTS ix_federation_post_holders_name
                ON federation_post_holders (name);
            CREATE INDEX IF NOT EXISTS ix_federation_post_holders_is_deleted
                ON federation_post_holders (is_deleted);

            CREATE TABLE IF NOT EXISTS federation_post_holder_members (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                federation_post_holder_id UUID NOT NULL
                    REFERENCES federation_post_holders(id) ON DELETE CASCADE,
                member_name VARCHAR(255) NOT NULL,
                designation VARCHAR(255),
                profile_photo_url TEXT,
                profile_photo_thumb_url TEXT,
                profile_photo_object_key VARCHAR(500),
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                created_by UUID,
                updated_by UUID,
                is_deleted BOOLEAN NOT NULL DEFAULT false,
                deleted_at TIMESTAMPTZ
            );

            CREATE INDEX IF NOT EXISTS ix_federation_post_holder_members_federation_post_holder_id
                ON federation_post_holder_members (federation_post_holder_id);
            CREATE INDEX IF NOT EXISTS ix_federation_post_holder_members_member_name
                ON federation_post_holder_members (member_name);
            CREATE INDEX IF NOT EXISTS ix_federation_post_holder_members_is_deleted
                ON federation_post_holder_members (is_deleted);
            """
        )
    )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        text(
            """
            DROP TABLE IF EXISTS federation_post_holder_members;
            DROP TABLE IF EXISTS federation_post_holders;
            """
        )
    )
