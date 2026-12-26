"""add password_reset_otps table

Revision ID: t1u2v3w4x5y6
Revises: s1t2u3v4w5x6
Create Date: 2026-12-26 15:10:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy import inspect

revision = "t1u2v3w4x5y6"
down_revision = "s1t2u3v4w5x6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not context.is_offline_mode():
        conn = op.get_bind()
        if inspect(conn).has_table("password_reset_otps"):
            return

    op.create_table(
        "password_reset_otps",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("otp_hash", sa.String(length=128), nullable=False),
        sa.Column(
            "attempts", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("updated_by", sa.UUID(), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_password_reset_otps_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_password_reset_otps")),
    )
    op.create_index(
        op.f("ix_password_reset_otps_user_id"),
        "password_reset_otps",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_password_reset_otps_email"),
        "password_reset_otps",
        ["email"],
        unique=False,
    )


def downgrade() -> None:
    if not context.is_offline_mode():
        conn = op.get_bind()
        if not inspect(conn).has_table("password_reset_otps"):
            return

    op.drop_index(
        op.f("ix_password_reset_otps_email"), table_name="password_reset_otps"
    )
    op.drop_index(
        op.f("ix_password_reset_otps_user_id"), table_name="password_reset_otps"
    )
    op.drop_table("password_reset_otps")
