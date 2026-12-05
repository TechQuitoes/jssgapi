from __future__ import annotations

from decimal import Decimal

from sqlalchemy import Boolean, Integer, Numeric, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class AdvertisementSubscriptionPlan(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "advertisement_subscription_plans"

    target_role: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="ALL",
        server_default=text("'ALL'"),
        index=True,
    )
    months: Mapped[int] = mapped_column(Integer, nullable=False)
    duration_type: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default="MONTHS",
        server_default=text("'MONTHS'"),
    )
    duration_value: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    label: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    sort_order: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    def __repr__(self) -> str:
        return (
            f"<AdvertisementSubscriptionPlan [{self.target_role}] "
            f"{self.duration_value} {self.duration_type} {self.price} {self.currency}>"
        )
