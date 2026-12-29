from __future__ import annotations

from sqlalchemy import Boolean, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class EmergencyContact(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Emergency & community helpline directory entry."""

    __tablename__ = "emergency_contacts"

    title: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    title_hi: Mapped[str | None] = mapped_column(String(255), nullable=True)
    phone_number: Mapped[str] = mapped_column(String(50), nullable=False)
    phone_digits: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    category: Mapped[str] = mapped_column(
        String(50), nullable=False, default="general", server_default="'general'", index=True
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    description_hi: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_important: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"), index=True
    )
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true"), index=True
    )
    search_latin: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:
        return f"<EmergencyContact {self.title} ({self.phone_number})>"
