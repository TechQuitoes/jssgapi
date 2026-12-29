"""purge legacy soft-deleted members and users so deleted numbers can re-register

Revision ID: v1w2x3y4z5a6
Revises: u1v2w3x4y5z6
Create Date: 2026-12-29 12:36:00.000000
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "v1w2x3y4z5a6"
down_revision = "u1v2w3x4y5z6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()

    # 1. Remove notifications pointing at soft-deleted members or users.
    conn.execute(
        text(
            """
            DELETE FROM notifications
            WHERE (
                entity_type = 'member'
                AND entity_id IN (SELECT id FROM members WHERE is_deleted IS TRUE)
            )
            OR entity_id IN (SELECT id FROM users WHERE is_deleted IS TRUE);
            """
        )
    )

    # 2. Remove media_objects and media rows owned by soft-deleted members or users.
    conn.execute(
        text(
            """
            DELETE FROM media_objects
            WHERE object_key IN (
                SELECT r2_object_key FROM media
                WHERE (
                    owner_type = 'member'
                    AND owner_id IN (SELECT id FROM members WHERE is_deleted IS TRUE)
                ) OR (
                    owner_type = 'user'
                    AND owner_id IN (SELECT id FROM users WHERE is_deleted IS TRUE)
                )
            )
            OR object_key IN (
                SELECT thumb_object_key FROM media
                WHERE thumb_object_key IS NOT NULL
                  AND (
                    (
                        owner_type = 'member'
                        AND owner_id IN (SELECT id FROM members WHERE is_deleted IS TRUE)
                    ) OR (
                        owner_type = 'user'
                        AND owner_id IN (SELECT id FROM users WHERE is_deleted IS TRUE)
                    )
                  )
            );
            """
        )
    )

    conn.execute(
        text(
            """
            DELETE FROM media
            WHERE (
                owner_type = 'member'
                AND owner_id IN (SELECT id FROM members WHERE is_deleted IS TRUE)
            ) OR (
                owner_type = 'user'
                AND owner_id IN (SELECT id FROM users WHERE is_deleted IS TRUE)
            );
            """
        )
    )

    # 3. Remove OTP records linked to soft-deleted users.
    conn.execute(
        text(
            """
            DELETE FROM otp_codes
            WHERE user_id IN (SELECT id FROM users WHERE is_deleted IS TRUE);
            """
        )
    )

    # 4. Hard-delete soft-deleted members (cascades family_members,
    #    member_group_memberships, professional_information, celebration_wish_logs;
    #    sets NULL on payments, receipts, trustees).
    conn.execute(text("DELETE FROM members WHERE is_deleted IS TRUE;"))

    # 5. Hard-delete soft-deleted users (cascades refresh_tokens, group_members,
    #    device_tokens, notifications.recipient_id, password_reset_otps;
    #    sets NULL on remaining FKs).
    conn.execute(text("DELETE FROM users WHERE is_deleted IS TRUE;"))


def downgrade() -> None:
    pass
