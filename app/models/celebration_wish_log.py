from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from sqlalchemy import Boolean, Date, ForeignKey, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class CelebrationWishLog(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Daily delivery ledger preventing duplicate automated celebration wishes."""

    __tablename__ = "celebration_wish_logs"
    __table_args__ = (
        UniqueConstraint(
            "member_id",
            "occasion",
            "wish_date",
            name="uq_celebration_wish_logs_member_occasion_date",
        ),
    )

    member_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    occasion: Mapped[str] = mapped_column(String(32), nullable=False)
    wish_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    recipient_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    recipient_phone: Mapped[str | None] = mapped_column(String(30), nullable=True)
    push_sent: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    in_app_saved: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    whatsapp_sent: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(32), default="SENT", server_default=text("'SENT'"), nullable=False
    )
    error_details: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    def __repr__(self) -> str:
        return (
            f"<CelebrationWishLog member={self.member_id} "
            f"occasion={self.occasion} date={self.wish_date}>"
        )
