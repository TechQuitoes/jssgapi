from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.group import SocialGroup
    from app.models.member import Member
    from app.models.payment import Payment


class ReceiptCounter(Base):
    """Atomic sequential counter per receipt series per financial year.

    Each (series, financial_year) pair gets its own row. The ``last_number``
    column is incremented under ``SELECT ... FOR UPDATE`` to guarantee
    gap-free numbering even under concurrent requests.
    """

    __tablename__ = "receipt_counters"
    __table_args__ = (
        UniqueConstraint("series", "financial_year", name="uq_receipt_counter_series_fy"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    series: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    financial_year: Mapped[str] = mapped_column(String(9), nullable=False, index=True)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class Receipt(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Generated receipt for a successful payment.

    Each receipt belongs to exactly one Payment. The ``receipt_number`` is a
    human-readable sequential identifier like ``JSSG/FEE/26-27/0001`` or
    ``JSSG/DON/26-27/0001``.
    """

    __tablename__ = "receipts"
    __table_args__ = (
        UniqueConstraint("receipt_number", name="uq_receipt_number"),
        Index("ix_receipts_payment_id", "payment_id"),
        Index("ix_receipts_receipt_type", "receipt_type"),
        Index("ix_receipts_financial_year", "financial_year"),
    )

    payment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("payments.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    receipt_number: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    receipt_type: Mapped[str] = mapped_column(
        String(20), nullable=False, index=True
    )  # "FEE" or "DONATION"
    financial_year: Mapped[str] = mapped_column(String(9), nullable=False, index=True)

    # Snapshot fields (denormalised so the receipt is self-contained)
    payer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payer_phone: Mapped[str | None] = mapped_column(String(30), nullable=True)
    group_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("social_groups.id", ondelete="SET NULL"),
        nullable=True,
    )
    group_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    member_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="SET NULL"),
        nullable=True,
    )
    order_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    transaction_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    amount: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(10), default="INR", nullable=False)
    purpose: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payment_method: Mapped[str | None] = mapped_column(String(50), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Storage
    storage_key: Mapped[str | None] = mapped_column(String(500), nullable=True)
    download_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Relationships
    payment: Mapped[Payment] = relationship()
    group: Mapped[SocialGroup | None] = relationship()
    member: Mapped[Member | None] = relationship()

    def __repr__(self) -> str:
        return f"<Receipt {self.receipt_number} ₹{self.amount} {self.receipt_type}>"
