from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

PlanTargetRole = Literal["ALL", "GUEST", "MEMBER", "GROUP_ADMIN", "SUPER_ADMIN"]
AdPaymentMode = Literal["TEST_BYPASS", "RAZORPAY"]


class SubscriptionDurationOption(BaseModel):
    id: UUID | None = None
    target_role: str = "ALL"
    duration_type: str = "MONTHS"
    duration_value: int = 1
    months: int
    label: str
    description: str
    price: Decimal
    currency: str = "INR"
    sort_order: int = 0
    is_active: bool = True
    is_default: bool = False


class SubscriptionPriceUpdate(BaseModel):
    months: int = Field(ge=1)
    price: Decimal = Field(gt=0)
    target_role: PlanTargetRole | None = None
    id: UUID | None = None


class SubscriptionPricingUpdate(BaseModel):
    plans: list[SubscriptionPriceUpdate] = Field(min_length=1)
    target_role: PlanTargetRole = "ALL"


class AdPlanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    target_role: str = "ALL"
    label: str
    description: str | None = None
    duration_type: str = "MONTHS"
    duration_value: int
    months: int
    price: Decimal
    currency: str = "INR"
    sort_order: int = 0
    is_active: bool = True
    is_default: bool = False
    created_at: datetime
    updated_at: datetime


class AdPlanCreate(BaseModel):
    target_role: PlanTargetRole = "ALL"
    label: str = Field(min_length=1, max_length=80)
    description: str | None = None
    duration_type: Literal["DAYS", "MONTHS"] = "MONTHS"
    duration_value: int = Field(ge=1, le=3650)
    price: Decimal = Field(gt=0)
    currency: str = "INR"
    sort_order: int = 0
    is_active: bool = True
    is_default: bool = False


class AdPlanUpdate(BaseModel):
    target_role: PlanTargetRole | None = None
    label: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = None
    duration_type: Literal["DAYS", "MONTHS"] | None = None
    duration_value: int | None = Field(default=None, ge=1, le=3650)
    price: Decimal | None = Field(default=None, gt=0)
    sort_order: int | None = None
    is_active: bool | None = None
    is_default: bool | None = None


class AdvertisementConfigOut(BaseModel):
    payment_mode: AdPaymentMode = "TEST_BYPASS"
    razorpay_enabled: bool = False
    require_approval: bool = True
    razorpay_key_id: str | None = None


class AdvertisementConfigUpdate(BaseModel):
    payment_mode: AdPaymentMode | None = None
    razorpay_enabled: bool | None = None
    require_approval: bool | None = None


class AdvertisementCreate(BaseModel):
    title: str
    person_name: str | None = None
    mobile_number: str | None = None
    group_id: UUID | None = None
    start_date: datetime | date | str | None = None
    end_date: datetime | date | str | None = None
    plan_id: UUID | None = None
    subscription_plan_id: UUID | None = None
    guest_plan_id: UUID | None = None
    subscription_months: int = 1
    cover_image_url: str | None = None
    cover_image_thumb_url: str | None = None
    large_image_url: str | None = None
    amount: Decimal | float | None = None
    payment_status: str | None = None
    payment_id: UUID | None = None
    description: str | None = None
    media_url: str | None = None
    media_type: str = "IMAGE"
    placement: str = "HOME_BANNER"
    target_url: str | None = None
    status: str | None = None
    is_active: bool = True
    submit_for_approval: bool | None = None
    test_submit: bool | None = None


class AdvertisementBookRequest(BaseModel):
    title: str
    person_name: str | None = None
    mobile_number: str | None = None
    group_id: UUID | None = None
    start_date: datetime | date | str | None = None
    end_date: datetime | date | str | None = None
    plan_id: UUID | None = None
    subscription_plan_id: UUID | None = None
    guest_plan_id: UUID | None = None
    subscription_months: int | None = None
    amount: Decimal | float | None = None
    cover_image_url: str | None = None
    cover_image_thumb_url: str | None = None
    large_image_url: str | None = None
    description: str | None = None
    placement: str = "HOME_BANNER"
    target_url: str | None = None
    test_submit: bool | None = None


class AdvertisementUpdate(BaseModel):
    title: str | None = None
    person_name: str | None = None
    mobile_number: str | None = None
    group_id: UUID | None = None
    start_date: datetime | date | None = None
    end_date: datetime | date | None = None
    subscription_months: int | None = None
    cover_image_url: str | None = None
    cover_image_thumb_url: str | None = None
    large_image_url: str | None = None
    amount: Decimal | float | None = None
    payment_status: str | None = None
    payment_id: UUID | None = None
    description: str | None = None
    media_url: str | None = None
    media_type: str | None = None
    placement: str | None = None
    target_url: str | None = None
    status: str | None = None
    is_active: bool | None = None
    admin_notes: str | None = None


class AdvertisementApproveRequest(BaseModel):
    approve: bool
    rejection_reason: str | None = None


class AdvertisementOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    person_name: str | None = None
    mobile_number: str | None = None
    description: str | None = None
    media_url: str | None = None
    media_type: str
    cover_image_url: str | None = None
    cover_image_thumb_url: str | None = None
    thumb_url: str | None = None
    large_image_url: str | None = None
    amount: Decimal | float | None = None
    subscription_months: int | None = 1
    subscription_plan_id: UUID | None = None
    plan_label: str | None = None
    duration_type: str | None = None
    duration_value: int | None = None
    currency: str | None = None
    purchased_at: datetime | None = None
    subscription_start_date: datetime | None = None
    subscription_expiry_date: datetime | None = None
    placement: str
    start_date: datetime | None = None
    end_date: datetime | None = None
    target_url: str | None = None
    status: str
    is_active: bool
    payment_status: str | None = None
    payment_mode: str | None = None
    payment_id: UUID | None = None
    transaction_id: str | None = None
    payment_method: str | None = None
    group_id: UUID | None = None
    group_name: str | None = None
    advertiser_id: UUID | None = None
    approved_by: UUID | None = None
    approved_at: datetime | None = None
    rejection_reason: str | None = None
    advertiser_type: str = "GROUP"
    guest_plan_id: UUID | None = None
    guest_plan_label: str | None = None
    submitted_at: datetime | None = None
    admin_notes: str | None = None
    paid_at: datetime | None = None
    razorpay_order_id: str | None = None
    razorpay_payment_id: str | None = None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _fill_thumb_url(self) -> AdvertisementOut:
        if not self.thumb_url:
            self.thumb_url = (
                self.cover_image_thumb_url or self.cover_image_url or self.media_url
            )
        return self


class AdvertisementImageUploadOut(BaseModel):
    url: str
    thumb_url: str | None = None
    cover_image_url: str | None = None
    large_image_url: str | None = None
    image_type: str
    media_id: UUID


class AdvertisementRenewRequest(BaseModel):
    """Payload to renew an expired advertisement for a new subscription period."""

    plan_id: UUID | None = None
    subscription_plan_id: UUID | None = None
    guest_plan_id: UUID | None = None
    subscription_months: int | None = Field(
        default=None,
        ge=1,
        description="Fallback number of months when plan_id is omitted",
    )
    amount: Decimal | float | None = None
    start_date: datetime | date | str | None = None
    end_date: datetime | date | str | None = None
    payment_method: str | None = None
    payment_status: str | None = None
    transaction_id: str | None = None


class AdvertisementPaymentOrderResponse(BaseModel):
    """Response returned when a Razorpay checkout order is initiated for an ad."""

    payment_id: UUID | None = None
    order_id: str
    razorpay_order_id: str
    razorpay_key_id: str
    amount: float
    amount_in_paise: int | None = None
    currency: str
    advertisement_id: UUID
    title: str


class AdvertisementPaymentVerifyRequest(BaseModel):
    """Request payload to verify Razorpay checkout for an advertisement."""

    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


class AdvertisementPaymentLinkRequest(BaseModel):
    """Optional overrides when generating a payment link for an ad or renewal."""

    amount: Decimal | float | None = Field(default=None, gt=0)
    subscription_months: int | None = Field(default=None, ge=1)


class AdvertisementManualPaymentRequest(BaseModel):
    """Payload to record an offline payment (Cash/Cheque/Bank/UPI) or Waive payment."""

    payment_method: str = Field(
        default="CASH", description="CASH, UPI, CHEQUE, BANK_TRANSFER, WAIVED"
    )
    transaction_id: str | None = None
    notes: str | None = None
    amount: Decimal | float | None = Field(
        default=None,
        gt=0,
        description="Optional manual amount adjustment (Super Admin only)",
    )
    auto_approve: bool = Field(
        default=True, description="Whether to immediately approve & activate the ad"
    )


class GuestAdPlanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    target_role: str = "GUEST"
    label: str
    description: str | None = None
    duration_type: str = "MONTHS"
    duration_value: int
    months: int
    price: Decimal
    currency: str = "INR"
    sort_order: int = 0
    is_active: bool = True
    is_default: bool = False
    created_at: datetime
    updated_at: datetime


class GuestAdPlanCreate(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    description: str | None = None
    duration_type: Literal["DAYS", "MONTHS"] = "MONTHS"
    duration_value: int = Field(ge=1, le=3650)
    price: Decimal = Field(gt=0)
    currency: str = "INR"
    sort_order: int = 0
    is_active: bool = True
    is_default: bool = False


class GuestAdPlanUpdate(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = None
    duration_type: Literal["DAYS", "MONTHS"] | None = None
    duration_value: int | None = Field(default=None, ge=1, le=3650)
    price: Decimal | None = Field(default=None, gt=0)
    sort_order: int | None = None
    is_active: bool | None = None
    is_default: bool | None = None


class GuestAdOrderPayload(BaseModel):
    payment_id: UUID
    order_id: str
    razorpay_order_id: str
    razorpay_key_id: str
    amount: float
    amount_in_paise: int
    currency: str = "INR"
    advertisement_id: UUID
    title: str


class GuestAdSubmitOut(BaseModel):
    advertisement: AdvertisementOut
    payment: GuestAdOrderPayload | None = None
    payment_mode: str = "RAZORPAY"
    payment_required: bool = True
    payment_status: str = "PENDING"
    show_approval_popup: bool = False
    popup_title: str | None = None
    popup_message: str | None = None


class AdvertisementSubmitResponse(BaseModel):
    advertisement: AdvertisementOut
    payment_mode: str
    payment_required: bool
    payment_status: str
    payment: GuestAdOrderPayload | None = None
    show_approval_popup: bool = False
    popup_title: str | None = None
    popup_message: str | None = None


class GuestAdPaymentVerifyOut(BaseModel):
    advertisement: AdvertisementOut
    payment_status: str
    transaction_id: str | None = None
    receipt_url: str | None = None
    show_approval_popup: bool = True
    popup_title: str
    popup_message: str


class GuestAdSummaryOut(BaseModel):
    total_guest_ads: int = 0
    pending_approval: int = 0
    approved_live: int = 0
    rejected: int = 0
    expired: int = 0
    unpaid_drafts: int = 0
    total_revenue: float = 0.0


class AdvertisementSummaryOut(BaseModel):
    total: int = 0
    active: int = 0
    pending_approval: int = 0
    rejected: int = 0
    expired: int = 0
    drafts: int = 0
    total_revenue: float = 0.0
