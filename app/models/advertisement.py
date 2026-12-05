from __future__ import annotations

import json
import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.constants import AdvertisementStatus
from app.models.base import Base, SoftDeleteMixin, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.advertisement_subscription_plan import AdvertisementSubscriptionPlan
    from app.models.group import SocialGroup
    from app.models.guest_advertisement_plan import GuestAdvertisementPlan
    from app.models.payment import Payment
    from app.models.user import User


class Advertisement(Base, UUIDPrimaryKeyMixin, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "advertisements"

    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    person_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    mobile_number: Mapped[str | None] = mapped_column(String(20), nullable=True)
    media_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_type: Mapped[str] = mapped_column(String(20), default="IMAGE")
    cover_image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    cover_image_thumb_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    cover_image_object_key: Mapped[str | None] = mapped_column(
        String(500), nullable=True
    )
    large_image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    large_image_object_key: Mapped[str | None] = mapped_column(
        String(500), nullable=True
    )
    amount: Mapped[Decimal | None] = mapped_column(
        Numeric(10, 2), nullable=True, default=Decimal("0.00")
    )
    subscription_months: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=1
    )
    subscription_plan_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "advertisement_subscription_plans.id",
            name="fk_advertisements_subscription_plan_id",
            ondelete="SET NULL",
        ),
        nullable=True,
    )
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    purchased_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    subscription_start_date: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    subscription_expiry_date: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    placement: Mapped[str] = mapped_column(
        String(50), nullable=False, default="HOME_BANNER"
    )
    start_date: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    end_date: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    target_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=AdvertisementStatus.APPROVED.value,
        index=True,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    payment_status: Mapped[str | None] = mapped_column(
        String(20), nullable=True, default="PENDING"
    )
    payment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("payments.id", ondelete="SET NULL"),
        nullable=True,
    )
    group_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("social_groups.id", ondelete="SET NULL"),
        nullable=True,
    )
    advertiser_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    advertiser_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="GROUP",
        server_default=text("'GROUP'"),
        index=True,
    )
    guest_plan_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "guest_advertisement_plans.id",
            name="fk_advertisements_guest_plan_id",
            ondelete="SET NULL",
        ),
        nullable=True,
    )
    guest_plan_label: Mapped[str | None] = mapped_column(String(80), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    payment_mode: Mapped[str | None] = mapped_column(String(20), nullable=True)
    admin_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    advertiser: Mapped[User | None] = relationship()
    group: Mapped[SocialGroup | None] = relationship(lazy="selectin")
    subscription_plan: Mapped[AdvertisementSubscriptionPlan | None] = relationship(
        lazy="selectin"
    )
    guest_plan: Mapped[GuestAdvertisementPlan | None] = relationship(lazy="selectin")
    payment: Mapped[Payment | None] = relationship(lazy="selectin")

    @property
    def group_name(self) -> str | None:
        return self.group.name if self.group else None

    @property
    def plan_label(self) -> str | None:
        if self.guest_plan_label:
            return self.guest_plan_label
        if self.guest_plan and self.guest_plan.label:
            return self.guest_plan.label
        if self.subscription_plan and self.subscription_plan.label:
            return self.subscription_plan.label
        if self.subscription_months:
            suffix = "s" if self.subscription_months > 1 else ""
            return f"{self.subscription_months} Month{suffix}"
        return None

    @property
    def duration_type(self) -> str:
        if self.guest_plan and self.guest_plan.duration_type:
            return self.guest_plan.duration_type
        if self.subscription_plan and self.subscription_plan.duration_type:
            return self.subscription_plan.duration_type
        return "MONTHS"

    @property
    def duration_value(self) -> int:
        if self.guest_plan and self.guest_plan.duration_value:
            return int(self.guest_plan.duration_value)
        if self.subscription_plan and self.subscription_plan.duration_value:
            return int(self.subscription_plan.duration_value)
        return int(self.subscription_months or 1)

    @property
    def transaction_id(self) -> str | None:
        if self.payment:
            return self.payment.provider_reference or self.payment.order_id
        return None

    @property
    def razorpay_order_id(self) -> str | None:
        return self.payment.order_id if self.payment else None

    @property
    def razorpay_payment_id(self) -> str | None:
        return self.payment.provider_reference if self.payment else None

    @property
    def paid_at(self) -> datetime | None:
        return self.payment.paid_at if self.payment else None

    @property
    def payment_method(self) -> str | None:
        if self.payment:
            if self.payment.provider_metadata:
                try:
                    meta = (
                        json.loads(self.payment.provider_metadata)
                        if isinstance(self.payment.provider_metadata, str)
                        else self.payment.provider_metadata
                    )
                    return meta.get("payment_method") or self.payment.provider
                except Exception:
                    pass
            return self.payment.provider
        return None

    def __repr__(self) -> str:
        return f"<Advertisement {self.title}>"
