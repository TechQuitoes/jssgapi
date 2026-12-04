from __future__ import annotations

from decimal import Decimal

from sqlalchemy import Boolean, Integer, Numeric, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class GuestAdvertisementPlan(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Dedicated advertisement subscription plans for Guest advertisers.

    Kept separate from ``advertisement_subscription_plans`` (used by Group Ads)
    so Super Admins can manage Guest pricing and durations (in days or months)
    independently.
    """

    __tablename__ = "guest_advertisement_plans"

    label: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_type: Mapped[str] = mapped_column(
        String(10), nullable=False, default="MONTHS", server_default=text("'MONTHS'")
    )
    duration_value: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    months: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(
        String(10), nullable=False, default="INR", server_default=text("'INR'")
    )
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    def __repr__(self) -> str:
        return (
            f"<GuestAdvertisementPlan {self.label} "
            f"({self.duration_value} {self.duration_type}) {self.price} {self.currency}>"
        )
