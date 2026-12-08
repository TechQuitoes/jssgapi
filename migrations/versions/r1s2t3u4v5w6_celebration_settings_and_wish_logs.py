"""add celebration_settings seed and celebration_wish_logs table

Revision ID: r1s2t3u4v5w6
Revises: q1r2s3t4u5v6
Create Date: 2026-12-08 14:30:00.000000
"""

from __future__ import annotations

import json

from alembic import op
from sqlalchemy import text

revision = "r1s2t3u4v5w6"
down_revision = "q1r2s3t4u5v6"
branch_labels = None
depends_on = None

DEFAULT_CELEBRATION_SETTINGS = {
    "auto_wish_enabled": True,
    "auto_wish_time": "08:00",
    "send_via_whatsapp": True,
    "send_via_push_notification": True,
    "birthday_template_hi": (
        "🎂 प्रिय {name} जी,\n\n"
        "JSSG Unity Group की ओर से आपको जन्मदिन की हार्दिक शुभकामनाएँ! 🎉\n\n"
        "ईश्वर से प्रार्थना है कि आपका जीवन खुशियों, अच्छे स्वास्थ्य, सुख और सफलता से भरा रहे। "
        "आपके सभी सपने पूरे हों और आने वाला वर्ष आपके लिए नई उमंग, तरक्की और यादगार पलों से भरा हो।\n\n"
        "आपका दिन हँसी, प्यार और अपनों के साथ ढेर सारी खुशियाँ लेकर आए। "
        "जन्मदिन की बहुत-बहुत बधाई! 🌸"
    ),
    "birthday_template_en": (
        "🎂 Dear {name} ji,\n\n"
        "Warmest birthday wishes to you from JSSG Unity Group! 🎉\n\n"
        "May God bless your life with immense joy, good health, peace, and great success. "
        "May all your dreams come true and the coming year be filled with new achievements, "
        "happiness, and cherished memories.\n\n"
        "Wishing you a very Happy Birthday! 🌸"
    ),
    "anniversary_template_hi": (
        "💐 प्रिय {names} जी,\n\n"
        "JSSG Unity Group की ओर से आपको और आपके जीवनसाथी को विवाह वर्षगांठ की हार्दिक शुभकामनाएँ! 💐\n\n"
        "आप दोनों का साथ प्रेम, विश्वास और आपसी समझ से हमेशा मजबूत बना रहे। "
        "ईश्वर आपके जीवन में सुख, शांति, समृद्धि और खुशियाँ बनाए रखे। "
        "आने वाले वर्ष आपके रिश्ते में और भी सुंदर यादें और खुशियाँ लेकर आएँ।\n\n"
        "आप दोनों को सुखद और मंगलमय विवाह वर्षगांठ की बहुत-बहुत बधाई! 🌸"
    ),
    "anniversary_template_en": (
        "💐 Dear {names} ji,\n\n"
        "Heartiest wedding anniversary wishes to you and your spouse from JSSG Unity Group! 💐\n\n"
        "May your bond of love, trust, and mutual understanding grow stronger each day. "
        "May God bless your journey together with abundant happiness, peace, and prosperity.\n\n"
        "Wishing you both a very Happy Wedding Anniversary! 🌸"
    ),
}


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
            VALUES (:k, CAST(:val AS jsonb), now())
            ON CONFLICT (key) DO NOTHING
            """
        ),
        {
            "k": "celebration_settings",
            "val": json.dumps(DEFAULT_CELEBRATION_SETTINGS, ensure_ascii=False),
        },
    )

    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS celebration_wish_logs (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                member_id UUID NOT NULL REFERENCES members(id) ON DELETE CASCADE,
                occasion VARCHAR(32) NOT NULL,
                wish_date DATE NOT NULL,
                recipient_user_id UUID REFERENCES users(id) ON DELETE SET NULL,
                recipient_phone VARCHAR(30),
                push_sent BOOLEAN NOT NULL DEFAULT false,
                in_app_saved BOOLEAN NOT NULL DEFAULT false,
                whatsapp_sent BOOLEAN NOT NULL DEFAULT false,
                status VARCHAR(32) NOT NULL DEFAULT 'SENT',
                error_details TEXT,
                details JSONB,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                created_by UUID,
                updated_by UUID,
                CONSTRAINT uq_celebration_wish_logs_member_occasion_date
                    UNIQUE (member_id, occasion, wish_date)
            );

            CREATE INDEX IF NOT EXISTS ix_celebration_wish_logs_member_id
                ON celebration_wish_logs (member_id);
            CREATE INDEX IF NOT EXISTS ix_celebration_wish_logs_wish_date
                ON celebration_wish_logs (wish_date);
            CREATE INDEX IF NOT EXISTS ix_celebration_wish_logs_recipient_user_id
                ON celebration_wish_logs (recipient_user_id);
            """
        )
    )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("DROP TABLE IF EXISTS celebration_wish_logs"))
    conn.execute(
        text("DELETE FROM app_settings WHERE key = 'celebration_settings'")
    )
