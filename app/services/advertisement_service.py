from __future__ import annotations

import calendar
import json
import logging
import uuid
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.constants import (
    AdvertisementStatus,
    AuditAction,
    PaymentStatus,
    PaymentWorkflow,
    RoleName,
    resolve_role_name,
)
from app.core.exceptions import (
    BadRequestException,
    ForbiddenException,
    NotFoundException,
)
from app.integrations.razorpay import (
    create_razorpay_order,
    fetch_razorpay_payment,
    verify_razorpay_payment_signature,
)
from app.models.advertisement import Advertisement
from app.models.advertisement_subscription_plan import AdvertisementSubscriptionPlan
from app.models.guest_advertisement_plan import GuestAdvertisementPlan
from app.models.notification import Notification
from app.models.payment import Payment
from app.models.user import User
from app.repositories.advertisement_repository import AdvertisementRepository
from app.repositories.advertisement_subscription_plan_repository import (
    AdvertisementSubscriptionPlanRepository,
)
from app.repositories.guest_advertisement_plan_repository import (
    GuestAdvertisementPlanRepository,
)
from app.repositories.media_repository import MediaRepository
from app.repositories.payment_repository import (
    PaymentRepository,
    PaymentTransactionRepository,
)
from app.schemas.advertisement import (
    GuestAdOrderPayload,
    GuestAdPlanCreate,
    GuestAdPlanUpdate,
)
from app.services.audit_service import AuditService
from app.services.media_service import MediaService
from app.services.media_storage import StorageBackend, get_storage
from app.services.receipt_service import ReceiptService
from app.utils.file_upload import MIME_SUFFIX, validate_image_upload

logger = logging.getLogger(__name__)

#: Recommended: 1200 x 628 px, Max 2MB
MAX_COVER_IMAGE_SIZE = 2 * 1024 * 1024
COVER_OBJECT_KEY_TEMPLATE = "advertisements/{ad_id}/cover/{unique}{suffix}"

#: Recommended: 1200 x 1800 px, Max 5MB
MAX_LARGE_IMAGE_SIZE = 5 * 1024 * 1024
LARGE_OBJECT_KEY_TEMPLATE = "advertisements/{ad_id}/large/{unique}{suffix}"

IST = timezone(timedelta(hours=5, minutes=30))


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _add_months(value: datetime, months: int) -> datetime:
    """Calendar-accurate expiry: 31 Jan + 1 month is the last day of February."""
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def compute_campaign_end(
    start_dt: datetime, duration_type: str, duration_value: int
) -> datetime:
    """Compute advertisement campaign end datetime from a Guest plan duration."""
    if duration_type.upper() == "DAYS":
        return start_dt + timedelta(days=duration_value)
    return _add_months(start_dt, duration_value)


def parse_start_datetime(raw: str | datetime | date | None) -> datetime:
    """Parse start_date string/date/datetime into UTC and forbid past IST dates."""
    now_utc = _now_utc()
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return now_utc

    parsed: datetime
    if isinstance(raw, datetime):
        parsed = raw if raw.tzinfo is not None else raw.replace(tzinfo=IST)
    elif isinstance(raw, date):
        parsed = datetime.combine(raw, time.min, tzinfo=IST)
    else:
        val = raw.strip()
        try:
            if "T" in val or " " in val:
                dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
                parsed = dt if dt.tzinfo is not None else dt.replace(tzinfo=IST)
            else:
                d = date.fromisoformat(val)
                parsed = datetime.combine(d, time.min, tzinfo=IST)
        except ValueError as exc:
            raise BadRequestException(
                "Invalid start_date format. Use YYYY-MM-DD or ISO-8601.",
                "INVALID_START_DATE",
            ) from exc

    today_ist = now_utc.astimezone(IST).date()
    start_date_ist = parsed.astimezone(IST).date()
    if start_date_ist < today_ist:
        raise BadRequestException(
            "Start date cannot be in the past.",
            "START_DATE_IN_PAST",
        )
    return parsed.astimezone(UTC)


def _derive_months(duration_type: str, duration_value: int) -> int:
    if duration_type.upper() == "MONTHS":
        return max(1, duration_value)
    return max(0, duration_value // 30)


def _validate_mobile_number(mobile_number: str) -> str:
    cleaned = mobile_number.strip()
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    if len(digits) < 10 or len(digits) > 15:
        raise BadRequestException(
            "Enter a valid 10-digit mobile number.",
            "INVALID_MOBILE_NUMBER",
        )
    return cleaned


class AdvertisementService:
    def __init__(
        self,
        session: AsyncSession,
        storage: StorageBackend | None = None,
    ):
        self.session = session
        self.storage = storage or get_storage()
        self.plans = AdvertisementSubscriptionPlanRepository(session)
        self.guest_plans = GuestAdvertisementPlanRepository(session)
        self.ads = AdvertisementRepository(session)
        self.payments = PaymentRepository(session)
        self.transactions = PaymentTransactionRepository(session)

    async def list_subscription_plans(
        self, *, active_only: bool = True
    ) -> list[AdvertisementSubscriptionPlan]:
        return await self.plans.list_plans(active_only=active_only)

    async def get_subscription_plan(self, months: int) -> AdvertisementSubscriptionPlan:
        plan = await self.plans.get_by_months(months)
        if plan is None or not plan.is_active:
            raise BadRequestException(
                "Select a valid advertisement subscription plan",
                "INVALID_SUBSCRIPTION_PLAN",
            )
        return plan

    async def resolve_plan(self, months: int) -> AdvertisementSubscriptionPlan:
        """Alias for :meth:`get_subscription_plan` used by the renewal endpoint."""
        return await self.get_subscription_plan(months)

    async def update_subscription_prices(
        self, updates: list[tuple[int, Decimal]]
    ) -> list[AdvertisementSubscriptionPlan]:
        plans: list[AdvertisementSubscriptionPlan] = []
        seen: set[int] = set()
        for months, price in updates:
            if months in seen:
                raise BadRequestException(
                    f"Duplicate price update for {months} month(s)",
                    "DUPLICATE_SUBSCRIPTION_PLAN",
                )
            seen.add(months)
            plan = await self.plans.get_by_months(months)
            if plan is None:
                raise NotFoundException("Advertisement subscription plan", str(months))
            if price <= 0:
                raise BadRequestException(
                    "Subscription price must be greater than zero",
                    "INVALID_SUBSCRIPTION_PRICE",
                )
            plan.price = price
            plans.append(plan)
        await self.session.flush()
        for plan in plans:
            await self.session.refresh(plan)
        return plans

    # ── Guest Advertisement Plans (Separate from Group Plans) ───────────

    async def list_guest_plans(
        self, *, active_only: bool = True
    ) -> list[GuestAdvertisementPlan]:
        return await self.guest_plans.list_plans(active_only=active_only)

    async def get_guest_plan(
        self, plan_id: uuid.UUID, *, require_active: bool = True
    ) -> GuestAdvertisementPlan:
        plan = await self.guest_plans.get_by_id(plan_id)
        if plan is None or (require_active and not plan.is_active):
            raise BadRequestException(
                "Select a valid guest advertisement plan",
                "INVALID_GUEST_PLAN",
            )
        return plan

    async def create_guest_plan(
        self, data: GuestAdPlanCreate, *, user_id: uuid.UUID | None = None
    ) -> GuestAdvertisementPlan:
        if data.is_default:
            await self.guest_plans.clear_default_except()

        months_val = _derive_months(data.duration_type, data.duration_value)
        plan = await self.guest_plans.create(
            label=data.label.strip(),
            description=data.description.strip() if data.description else None,
            duration_type=data.duration_type,
            duration_value=data.duration_value,
            months=months_val,
            price=Decimal(str(data.price)).quantize(Decimal("0.01")),
            currency=data.currency.upper(),
            sort_order=data.sort_order,
            is_active=data.is_active,
            is_default=data.is_default,
            created_by=user_id,
            updated_by=user_id,
        )
        await AuditService(self.session).log(
            AuditAction.GUEST_ADVERTISEMENT_PLAN_MANAGE,
            user_id=user_id,
            entity_type="guest_advertisement_plan",
            entity_id=plan.id,
            details={"action": "create", "label": plan.label, "price": str(plan.price)},
        )
        return plan

    async def update_guest_plan(
        self,
        plan_id: uuid.UUID,
        data: GuestAdPlanUpdate,
        *,
        user_id: uuid.UUID | None = None,
    ) -> GuestAdvertisementPlan:
        plan = await self.guest_plans.get_by_id(plan_id)
        if plan is None:
            raise NotFoundException("Guest advertisement plan", str(plan_id))

        dump = data.model_dump(exclude_unset=True)
        if dump.get("is_default") is True:
            await self.guest_plans.clear_default_except(plan.id)

        if "label" in dump and dump["label"] is not None:
            plan.label = dump["label"].strip()
        if "description" in dump:
            plan.description = dump["description"].strip() if dump["description"] else None
        if "duration_type" in dump and dump["duration_type"] is not None:
            plan.duration_type = dump["duration_type"]
        if "duration_value" in dump and dump["duration_value"] is not None:
            plan.duration_value = int(dump["duration_value"])
        if "duration_type" in dump or "duration_value" in dump:
            plan.months = _derive_months(plan.duration_type, plan.duration_value)
        if "price" in dump and dump["price"] is not None:
            plan.price = Decimal(str(dump["price"])).quantize(Decimal("0.01"))
        if "sort_order" in dump and dump["sort_order"] is not None:
            plan.sort_order = int(dump["sort_order"])
        if "is_active" in dump and dump["is_active"] is not None:
            plan.is_active = bool(dump["is_active"])
        if "is_default" in dump and dump["is_default"] is not None:
            plan.is_default = bool(dump["is_default"])
        plan.updated_by = user_id

        await self.session.flush()
        await self.session.refresh(plan)
        await AuditService(self.session).log(
            AuditAction.GUEST_ADVERTISEMENT_PLAN_MANAGE,
            user_id=user_id,
            entity_type="guest_advertisement_plan",
            entity_id=plan.id,
            details={"action": "update", "label": plan.label, "price": str(plan.price)},
        )
        return plan

    async def delete_guest_plan(
        self, plan_id: uuid.UUID, *, user_id: uuid.UUID | None = None
    ) -> dict[str, object]:
        plan = await self.guest_plans.get_by_id(plan_id)
        if plan is None:
            raise NotFoundException("Guest advertisement plan", str(plan_id))

        used_count = (
            await self.session.execute(
                select(func.count(Advertisement.id)).where(
                    Advertisement.guest_plan_id == plan.id
                )
            )
        ).scalar_one()

        if used_count > 0:
            plan.is_active = False
            plan.is_default = False
            plan.updated_by = user_id
            await self.session.flush()
            return {"deleted": False, "deactivated": True, "id": str(plan.id)}

        await self.guest_plans.delete(plan)
        await AuditService(self.session).log(
            AuditAction.GUEST_ADVERTISEMENT_PLAN_MANAGE,
            user_id=user_id,
            entity_type="guest_advertisement_plan",
            entity_id=plan_id,
            details={"action": "delete", "label": plan.label},
        )
        return {"deleted": True, "deactivated": False, "id": str(plan_id)}

    # ── Guest Ad Submission & Payment Lifecycle ─────────────────────────

    def _validate_guest_images(
        self,
        *,
        cover_file_name: str | None,
        cover_content: bytes | None,
        cover_mime_type: str | None,
        large_file_name: str | None,
        large_content: bytes | None,
        large_mime_type: str | None,
        require_both: bool = True,
    ) -> None:
        if require_both and not cover_content:
            raise BadRequestException(
                "Cover image is required.", "COVER_IMAGE_REQUIRED"
            )
        if require_both and not large_content:
            raise BadRequestException(
                "Large image is required.", "LARGE_IMAGE_REQUIRED"
            )

        if cover_content:
            if len(cover_content) > MAX_COVER_IMAGE_SIZE:
                raise BadRequestException(
                    "Cover image is larger than 2MB limit",
                    "COVER_IMAGE_TOO_LARGE",
                )
            validate_image_upload(
                cover_file_name,
                cover_mime_type,
                cover_content,
                error_code="INVALID_COVER_IMAGE",
            )

        if large_content:
            if len(large_content) > MAX_LARGE_IMAGE_SIZE:
                raise BadRequestException(
                    "Large image is larger than 5MB limit",
                    "LARGE_IMAGE_TOO_LARGE",
                )
            validate_image_upload(
                large_file_name,
                large_mime_type,
                large_content,
                error_code="INVALID_LARGE_IMAGE",
            )

    def _create_order_for_guest_ad(
        self,
        ad: Advertisement,
        *,
        amount: Decimal,
        user_id: uuid.UUID,
    ) -> tuple[dict, Payment]:
        receipt_ref = f"gad_{str(ad.id)[:12]}_{uuid.uuid4().hex[:4]}"
        notes = {
            "workflow": PaymentWorkflow.GUEST_ADVERTISEMENT.value,
            "advertisement_id": str(ad.id),
            "guest_user_id": str(user_id),
            "person_name": (ad.person_name or "Guest")[:50],
            "mobile_number": (ad.mobile_number or "")[:20],
            "title": (ad.title or "Guest Ad")[:50],
        }
        rzp_order = create_razorpay_order(
            amount=amount,
            currency=ad.currency or "INR",
            receipt=receipt_ref,
            notes=notes,
        )
        meta = {
            "workflow": PaymentWorkflow.GUEST_ADVERTISEMENT.value,
            "advertisement_id": str(ad.id),
            "title": ad.title,
            "person_name": ad.person_name,
            "mobile_number": ad.mobile_number,
            "guest_user_id": str(user_id),
            "guest_plan_label": ad.guest_plan_label,
        }
        payment = Payment(
            member_id=None,
            group_id=None,
            obligation_id=None,
            fee_id=None,
            order_id=rzp_order["id"],
            amount=amount,
            currency=ad.currency or "INR",
            status=PaymentStatus.PENDING.value,
            provider="RAZORPAY",
            provider_reference=None,
            paid_at=None,
            provider_metadata=json.dumps(meta),
            workflow=PaymentWorkflow.GUEST_ADVERTISEMENT.value,
        )
        self.session.add(payment)
        return rzp_order, payment

    def _order_payload(
        self, ad: Advertisement, payment: Payment, rzp_order: dict
    ) -> GuestAdOrderPayload:
        settings = get_settings()
        amt_float = float(Decimal(str(payment.amount)))
        return GuestAdOrderPayload(
            payment_id=payment.id,
            order_id=rzp_order["id"],
            razorpay_order_id=rzp_order["id"],
            razorpay_key_id=settings.razorpay_key_id or "",
            amount=amt_float,
            amount_in_paise=int(Decimal(str(payment.amount)) * 100),
            currency=payment.currency or "INR",
            advertisement_id=ad.id,
            title=ad.title,
        )

    async def submit_guest_advertisement(
        self,
        *,
        current_user: User,
        person_name: str,
        mobile_number: str,
        title: str,
        start_date: str | datetime | date | None,
        guest_plan_id: uuid.UUID | None,
        cover_file_name: str | None,
        cover_content: bytes | None,
        cover_mime_type: str | None,
        large_file_name: str | None,
        large_content: bytes | None,
        large_mime_type: str | None,
        description: str | None = None,
        target_url: str | None = None,
        placement: str = "HOME_BANNER",
        ip_address: str | None = None,
        user_agent: str | None = None,
        base_url: str | None = None,
    ) -> tuple[Advertisement, GuestAdOrderPayload]:
        clean_title = (title or "").strip()
        clean_name = (person_name or "").strip()
        if not clean_title:
            raise BadRequestException("Advertisement title is required.", "TITLE_REQUIRED")
        if not clean_name:
            raise BadRequestException("Name is required.", "PERSON_NAME_REQUIRED")
        clean_mobile = _validate_mobile_number(mobile_number)

        self._validate_guest_images(
            cover_file_name=cover_file_name,
            cover_content=cover_content,
            cover_mime_type=cover_mime_type,
            large_file_name=large_file_name,
            large_content=large_content,
            large_mime_type=large_mime_type,
            require_both=True,
        )

        if guest_plan_id is not None:
            plan = await self.get_guest_plan(guest_plan_id, require_active=True)
        else:
            plan = await self.guest_plans.get_default()
            if plan is None:
                raise BadRequestException(
                    "No active guest advertisement plans configured.",
                    "NO_GUEST_PLANS",
                )

        start_dt = parse_start_datetime(start_date)
        end_dt = compute_campaign_end(
            start_dt, plan.duration_type, plan.duration_value
        )
        plan_price = Decimal(str(plan.price)).quantize(Decimal("0.01"))
        if plan_price <= Decimal("0"):
            raise BadRequestException(
                "Guest plan price must be greater than zero.",
                "INVALID_GUEST_PLAN_PRICE",
            )

        ad = await self.ads.create(
            advertiser_id=current_user.id,
            advertiser_type="GUEST",
            group_id=None,
            title=clean_title,
            person_name=clean_name,
            mobile_number=clean_mobile,
            description=description.strip() if description else None,
            placement=placement or "HOME_BANNER",
            start_date=start_dt,
            end_date=end_dt,
            target_url=target_url.strip() if target_url else None,
            amount=plan_price,
            subscription_months=plan.months,
            subscription_plan_id=None,
            guest_plan_id=plan.id,
            guest_plan_label=plan.label,
            currency=plan.currency,
            purchased_at=None,
            subscription_start_date=start_dt,
            subscription_expiry_date=end_dt,
            status=AdvertisementStatus.DRAFT.value,
            is_active=False,
            payment_status=PaymentStatus.PENDING.value,
        )
        await self.session.flush()

        if cover_content:
            await self.upload_cover(
                ad,
                file_name=cover_file_name,
                content=cover_content,
                mime_type=cover_mime_type,
                uploaded_by=current_user.id,
                ip_address=ip_address,
                user_agent=user_agent,
                base_url=base_url,
            )
        if large_content:
            await self.upload_large(
                ad,
                file_name=large_file_name,
                content=large_content,
                mime_type=large_mime_type,
                uploaded_by=current_user.id,
                ip_address=ip_address,
                user_agent=user_agent,
                base_url=base_url,
            )

        rzp_order, payment = self._create_order_for_guest_ad(
            ad, amount=plan_price, user_id=current_user.id
        )
        await self.session.flush()

        ad.payment_id = payment.id
        ad.payment_status = PaymentStatus.PENDING.value
        await AuditService(self.session).log(
            AuditAction.GUEST_ADVERTISEMENT_SUBMIT,
            user_id=current_user.id,
            entity_type="advertisement",
            entity_id=ad.id,
            details={
                "title": ad.title,
                "guest_plan_id": str(plan.id),
                "amount": str(plan_price),
                "razorpay_order_id": rzp_order["id"],
            },
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await self.session.flush()
        await self.session.refresh(ad)

        return ad, self._order_payload(ad, payment, rzp_order)

    def _assert_guest_ad_access(self, ad: Advertisement, user: User) -> None:
        if ad.advertiser_type != "GUEST":
            raise BadRequestException(
                "This endpoint is only valid for guest advertisements.",
                "NOT_A_GUEST_AD",
            )
        role = resolve_role_name(user.role.name) if user.role else None
        if role is RoleName.SUPER_ADMIN:
            return
        if ad.advertiser_id != user.id:
            raise ForbiddenException("You can only manage your own advertisements.")

    async def create_guest_ad_payment_order(
        self, advertisement_id: uuid.UUID, *, current_user: User
    ) -> GuestAdOrderPayload:
        ad = await self.ads.get_by_id(advertisement_id)
        if ad is None or ad.is_deleted:
            raise NotFoundException("Advertisement", str(advertisement_id))
        self._assert_guest_ad_access(ad, current_user)

        if (ad.payment_status or "").upper() == "PAID":
            raise BadRequestException(
                "Payment is already completed for this advertisement.",
                "ALREADY_PAID",
            )
        if ad.status == AdvertisementStatus.APPROVED.value:
            raise BadRequestException(
                "Advertisement is already approved.", "ALREADY_APPROVED"
            )

        amount = Decimal(str(ad.amount or 0)).quantize(Decimal("0.01"))
        if amount <= Decimal("0"):
            raise BadRequestException(
                "Payable amount must be greater than zero.", "INVALID_AMOUNT"
            )

        rzp_order, payment = self._create_order_for_guest_ad(
            ad, amount=amount, user_id=current_user.id
        )
        await self.session.flush()

        ad.payment_id = payment.id
        ad.payment_status = PaymentStatus.PENDING.value
        await self.session.flush()
        await self.session.refresh(ad)

        return self._order_payload(ad, payment, rzp_order)

    async def complete_guest_ad_payment(
        self,
        *,
        ad: Advertisement,
        payment: Payment,
        razorpay_order_id: str,
        razorpay_payment_id: str,
        payment_method: str | None = None,
        gateway_response: dict | None = None,
        actor_user_id: uuid.UUID | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> tuple[Advertisement, str | None]:
        """Idempotently mark Guest Ad payment as PAID and move ad into PENDING_APPROVAL."""
        now_dt = _now_utc()
        already_paid = (
            (ad.payment_status or "").upper() == "PAID"
            and payment.status == PaymentStatus.SUCCESS.value
        )

        if not already_paid:
            payment.status = PaymentStatus.SUCCESS.value
            payment.provider_reference = razorpay_payment_id
            payment.paid_at = payment.paid_at or now_dt

            try:
                meta = (
                    json.loads(payment.provider_metadata)
                    if isinstance(payment.provider_metadata, str)
                    else dict(payment.provider_metadata or {})
                )
            except Exception:
                meta = {}
            if payment_method:
                meta["payment_method"] = payment_method
            if gateway_response:
                meta["razorpay_payment"] = gateway_response
            meta["advertisement_id"] = str(ad.id)
            meta["person_name"] = ad.person_name
            meta["mobile_number"] = ad.mobile_number
            meta["title"] = ad.title
            payment.provider_metadata = json.dumps(meta)

            existing_tx = await self.transactions.get_by_razorpay_payment_id(
                razorpay_payment_id
            )
            if existing_tx is None:
                await self.transactions.create_for_payment(
                    payment,
                    transaction_type="GUEST_AD_PAYMENT_CAPTURED",
                    status=PaymentStatus.SUCCESS.value,
                    razorpay_order_id=razorpay_order_id,
                    razorpay_payment_id=razorpay_payment_id,
                    provider_transaction_id=razorpay_payment_id,
                    payment_method=payment_method or "checkout",
                    amount=Decimal(str(payment.amount)),
                    paid_at=payment.paid_at,
                    gateway_response=json.dumps(gateway_response)
                    if gateway_response
                    else None,
                )

            ad.payment_id = payment.id
            ad.payment_status = "PAID"
            ad.purchased_at = ad.purchased_at or now_dt
            ad.submitted_at = ad.submitted_at or now_dt
            # CRITICAL: Guest Ad stays PENDING_APPROVAL and inactive until Super Admin approves.
            if ad.status != AdvertisementStatus.APPROVED.value:
                ad.status = AdvertisementStatus.PENDING_APPROVAL.value
                ad.is_active = False

            await AuditService(self.session).log(
                AuditAction.PAYMENT_VERIFY,
                user_id=actor_user_id or ad.advertiser_id,
                entity_type="advertisement",
                entity_id=ad.id,
                details={
                    "workflow": PaymentWorkflow.GUEST_ADVERTISEMENT.value,
                    "razorpay_order_id": razorpay_order_id,
                    "razorpay_payment_id": razorpay_payment_id,
                    "amount": str(payment.amount),
                },
                ip_address=ip_address,
                user_agent=user_agent,
            )

        receipt_url: str | None = None
        receipt_no = razorpay_payment_id
        try:
            receipt = await ReceiptService(self.session).get_or_create_receipt(
                payment,
                donor_name=ad.person_name,
                donor_phone=ad.mobile_number,
                purpose=f"Guest Advertisement: {ad.title}",
            )
            receipt_url = receipt.download_url
            receipt_no = receipt.receipt_number or receipt_no
        except Exception as exc:
            logger.warning("Failed to generate guest ad receipt: %s", exc)

        # Deduplicated notification for Super Admin + Guest
        try:
            n_check = await self.session.execute(
                select(Notification.id)
                .where(
                    Notification.entity_id == ad.id,
                    Notification.notification_type == "AD_PAYMENT",
                )
                .limit(1)
            )
            if n_check.scalar_one_or_none() is None:
                from app.services.notification_service import create_payment_notification

                await create_payment_notification(
                    self.session,
                    category="ad_payment",
                    amount=Decimal(str(payment.amount or ad.amount or 0)),
                    group_id=None,
                    donor_name=ad.person_name,
                    purpose=f"Guest Ad: {ad.title}",
                    receipt_no=receipt_no,
                    transaction_id=razorpay_payment_id,
                    order_id=razorpay_order_id,
                    recipient_id=ad.advertiser_id,
                    payment_id=ad.id,
                    sent_at=now_dt,
                    link="/admin/advertisements?tab=guest",
                )
        except Exception as exc:
            logger.warning("Failed to send guest ad payment notification: %s", exc)

        await self.session.flush()
        await self.session.refresh(ad)
        return ad, receipt_url

    async def verify_guest_ad_payment(
        self,
        advertisement_id: uuid.UUID,
        *,
        razorpay_order_id: str,
        razorpay_payment_id: str,
        razorpay_signature: str,
        current_user: User,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> tuple[Advertisement, str | None]:
        ad = await self.ads.get_by_id(advertisement_id)
        if ad is None or ad.is_deleted:
            raise NotFoundException("Advertisement", str(advertisement_id))
        self._assert_guest_ad_access(ad, current_user)

        payment = await self.payments.get_by_order_id(razorpay_order_id)
        if payment is None and ad.payment_id:
            payment = await self.payments.get_by_id(ad.payment_id)
        if payment is None or payment.order_id != razorpay_order_id:
            raise BadRequestException(
                "Payment order does not match this advertisement.",
                "PAYMENT_ORDER_MISMATCH",
            )

        is_valid = verify_razorpay_payment_signature(
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_signature=razorpay_signature,
        )
        if not is_valid:
            raise BadRequestException(
                "Invalid Razorpay payment signature.",
                "INVALID_PAYMENT_SIGNATURE",
            )

        if (
            (ad.payment_status or "").upper() == "PAID"
            and payment.status == PaymentStatus.SUCCESS.value
        ):
            return await self.complete_guest_ad_payment(
                ad=ad,
                payment=payment,
                razorpay_order_id=razorpay_order_id,
                razorpay_payment_id=razorpay_payment_id,
                actor_user_id=current_user.id,
                ip_address=ip_address,
                user_agent=user_agent,
            )

        rz_payment = fetch_razorpay_payment(razorpay_payment_id)
        if rz_payment.get("status") != "captured":
            raise BadRequestException(
                f"Payment {razorpay_payment_id} is not captured on gateway "
                f"(status: {rz_payment.get('status')}).",
                "PAYMENT_NOT_CAPTURED",
            )

        return await self.complete_guest_ad_payment(
            ad=ad,
            payment=payment,
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            payment_method=rz_payment.get("method", "checkout"),
            gateway_response=rz_payment,
            actor_user_id=current_user.id,
            ip_address=ip_address,
            user_agent=user_agent,
        )

    async def create_manual_guest_ad(
        self,
        *,
        current_user: User,
        person_name: str,
        mobile_number: str,
        title: str,
        start_date: str | datetime | date | None,
        end_date: str | datetime | date | None = None,
        guest_plan_id: uuid.UUID | None = None,
        custom_amount: Decimal | float | None = None,
        payment_method: str = "CASH",
        transaction_id: str | None = None,
        admin_notes: str | None = None,
        auto_approve: bool = True,
        description: str | None = None,
        target_url: str | None = None,
        placement: str = "HOME_BANNER",
        cover_file_name: str | None = None,
        cover_content: bytes | None = None,
        cover_mime_type: str | None = None,
        large_file_name: str | None = None,
        large_content: bytes | None = None,
        large_mime_type: str | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        base_url: str | None = None,
    ) -> Advertisement:
        """Create a Guest Advertisement manually from Admin Panel with optional custom price."""
        clean_title = (title or "").strip()
        clean_name = (person_name or "").strip()
        if not clean_title:
            raise BadRequestException("Advertisement title is required.", "TITLE_REQUIRED")
        if not clean_name:
            raise BadRequestException("Guest name is required.", "PERSON_NAME_REQUIRED")
        clean_mobile = _validate_mobile_number(mobile_number)

        self._validate_guest_images(
            cover_file_name=cover_file_name,
            cover_content=cover_content,
            cover_mime_type=cover_mime_type,
            large_file_name=large_file_name,
            large_content=large_content,
            large_mime_type=large_mime_type,
            require_both=False,
        )

        plan: GuestAdvertisementPlan | None = None
        if guest_plan_id is not None:
            plan = await self.get_guest_plan(guest_plan_id, require_active=False)

        start_dt = _now_utc()
        if start_date:
            if isinstance(start_date, datetime):
                start_dt = start_date if start_date.tzinfo else start_date.replace(tzinfo=IST)
            elif isinstance(start_date, date):
                start_dt = datetime.combine(start_date, time.min, tzinfo=IST)
            else:
                val = start_date.strip()
                dt = (
                    datetime.fromisoformat(val.replace("Z", "+00:00"))
                    if ("T" in val or " " in val)
                    else datetime.combine(date.fromisoformat(val), time.min, tzinfo=IST)
                )
                start_dt = dt if dt.tzinfo else dt.replace(tzinfo=IST)
            start_dt = start_dt.astimezone(UTC)

        if end_date:
            if isinstance(end_date, datetime):
                end_dt = end_date if end_date.tzinfo else end_date.replace(tzinfo=IST)
            elif isinstance(end_date, date):
                end_dt = datetime.combine(end_date, time.min, tzinfo=IST)
            else:
                val = end_date.strip()
                dt = (
                    datetime.fromisoformat(val.replace("Z", "+00:00"))
                    if ("T" in val or " " in val)
                    else datetime.combine(date.fromisoformat(val), time.min, tzinfo=IST)
                )
                end_dt = dt if dt.tzinfo else dt.replace(tzinfo=IST)
            end_dt = end_dt.astimezone(UTC)
        elif plan is not None:
            end_dt = compute_campaign_end(start_dt, plan.duration_type, plan.duration_value)
        else:
            end_dt = _add_months(start_dt, 1)

        method_upper = (payment_method or "CASH").strip().upper()
        if method_upper == "WAIVED":
            final_amount = Decimal("0.00")
        elif custom_amount is not None:
            final_amount = Decimal(str(custom_amount)).quantize(Decimal("0.01"))
            if final_amount <= Decimal("0"):
                raise BadRequestException(
                    "Custom amount must be greater than zero.",
                    "INVALID_AMOUNT",
                )
        elif plan is not None:
            final_amount = Decimal(str(plan.price)).quantize(Decimal("0.01"))
        else:
            raise BadRequestException(
                "Select a guest plan or enter a custom amount.",
                "AMOUNT_OR_PLAN_REQUIRED",
            )

        now_dt = _now_utc()
        is_waived = method_upper == "WAIVED"
        is_pending_payment = method_upper == "PENDING"
        pay_status = (
            "WAIVED"
            if is_waived
            else (PaymentStatus.PENDING.value if is_pending_payment else "PAID")
        )
        can_approve = auto_approve and not is_pending_payment
        ad_status = (
            AdvertisementStatus.APPROVED.value
            if can_approve
            else (
                AdvertisementStatus.DRAFT.value
                if is_pending_payment
                else AdvertisementStatus.PENDING_APPROVAL.value
            )
        )

        ad = await self.ads.create(
            advertiser_id=current_user.id,
            advertiser_type="GUEST",
            group_id=None,
            title=clean_title,
            person_name=clean_name,
            mobile_number=clean_mobile,
            description=description.strip() if description else None,
            placement=placement or "HOME_BANNER",
            start_date=start_dt,
            end_date=end_dt,
            target_url=target_url.strip() if target_url else None,
            amount=final_amount,
            subscription_months=plan.months if plan else 1,
            subscription_plan_id=None,
            guest_plan_id=plan.id if plan else None,
            guest_plan_label=plan.label if plan else "Custom Manual Plan",
            currency=plan.currency if plan else "INR",
            purchased_at=None if is_pending_payment else now_dt,
            submitted_at=None if is_pending_payment else now_dt,
            subscription_start_date=start_dt,
            subscription_expiry_date=end_dt,
            status=ad_status,
            is_active=can_approve,
            approved_by=current_user.id if can_approve else None,
            approved_at=now_dt if can_approve else None,
            payment_status=pay_status,
            admin_notes=admin_notes.strip() if admin_notes else None,
        )
        await self.session.flush()

        if cover_content:
            await self.upload_cover(
                ad,
                file_name=cover_file_name,
                content=cover_content,
                mime_type=cover_mime_type,
                uploaded_by=current_user.id,
                ip_address=ip_address,
                user_agent=user_agent,
                base_url=base_url,
            )
        if large_content:
            await self.upload_large(
                ad,
                file_name=large_file_name,
                content=large_content,
                mime_type=large_mime_type,
                uploaded_by=current_user.id,
                ip_address=ip_address,
                user_agent=user_agent,
                base_url=base_url,
            )

        if not is_waived and not is_pending_payment:
            txn_ref = (
                (transaction_id or "").strip()
                or f"GAD-{now_dt.strftime('%Y%m%d')}-{str(ad.id)[:6].upper()}"
            )
            meta = {
                "payment_method": method_upper,
                "notes": admin_notes,
                "advertisement_id": str(ad.id),
                "person_name": ad.person_name,
                "mobile_number": ad.mobile_number,
                "title": ad.title,
                "recorded_by": str(current_user.id),
                "workflow": PaymentWorkflow.GUEST_ADVERTISEMENT.value,
            }
            payment = Payment(
                member_id=None,
                group_id=None,
                obligation_id=None,
                fee_id=None,
                order_id=f"gad_man_{str(uuid.uuid4())[:8]}",
                amount=final_amount,
                currency=ad.currency or "INR",
                status=PaymentStatus.SUCCESS.value,
                provider="OFFLINE" if method_upper in ("CASH", "CHEQUE") else "BANK_DIRECT",
                provider_reference=txn_ref,
                paid_at=now_dt,
                provider_metadata=json.dumps(meta),
                workflow=PaymentWorkflow.GUEST_ADVERTISEMENT.value,
            )
            self.session.add(payment)
            await self.session.flush()
            ad.payment_id = payment.id

        await AuditService(self.session).log(
            AuditAction.ADVERTISEMENT_CREATE,
            user_id=current_user.id,
            entity_type="advertisement",
            entity_id=ad.id,
            details={
                "advertiser_type": "GUEST",
                "manual": True,
                "amount": str(final_amount),
                "payment_method": method_upper,
            },
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await self.session.flush()
        await self.session.refresh(ad)
        return ad

    async def notify_guest_ad_decision(
        self, ad: Advertisement, *, approved: bool
    ) -> None:
        """Send push + DB notification to the Guest user when Super Admin decides."""
        if ad.advertiser_type != "GUEST" or ad.advertiser_id is None:
            return
        try:
            from app.services.notification_service import send_push_notification_to_user

            if approved:
                title = "Advertisement Approved"
                body = (
                    f'Your advertisement "{ad.title}" has been verified and approved. '
                    "It is now live."
                )
                notif_type = "GUEST_AD_APPROVED"
            else:
                title = "Advertisement Rejected"
                reason = ad.rejection_reason or "Rejected by Super Admin"
                body = f'Your advertisement "{ad.title}" was rejected: {reason}'
                notif_type = "GUEST_AD_REJECTED"

            notif = Notification(
                recipient_id=ad.advertiser_id,
                title=title,
                body=body,
                data=json.dumps(
                    {
                        "type": notif_type,
                        "advertisement_id": str(ad.id),
                        "title": ad.title,
                        "status": ad.status,
                    }
                ),
                notification_type=notif_type,
                entity_type="advertisement",
                entity_id=ad.id,
                sent_at=_now_utc(),
            )
            self.session.add(notif)
            await self.session.flush()

            await send_push_notification_to_user(
                self.session,
                user_id=ad.advertiser_id,
                title=title,
                body=body,
                data={
                    "type": notif_type,
                    "advertisement_id": str(ad.id),
                },
            )
        except Exception as exc:
            logger.warning("Could not notify guest user about ad decision: %s", exc)

    async def upload_cover(
        self,
        ad: Advertisement,
        *,
        file_name: str | None,
        content: bytes,
        mime_type: str | None,
        uploaded_by: uuid.UUID | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        base_url: str | None = None,
    ) -> str:
        """Upload or replace advertisement cover image (max 2MB, 1200x628)."""
        if len(content) > MAX_COVER_IMAGE_SIZE:
            raise BadRequestException(
                "Cover image is larger than 2MB limit",
                "COVER_IMAGE_TOO_LARGE",
            )

        safe_name, safe_mime = validate_image_upload(
            file_name, mime_type, content, error_code="INVALID_COVER_IMAGE"
        )
        object_key = COVER_OBJECT_KEY_TEMPLATE.format(
            ad_id=ad.id,
            unique=uuid.uuid4().hex,
            suffix=MIME_SUFFIX[safe_mime],
        )
        previous_key = (ad.cover_image_object_key or "").strip() or None

        media = await MediaService(self.session, storage=self.storage).upload(
            owner_type="advertisement",
            owner_id=ad.id,
            file_name=safe_name,
            content=content,
            mime_type=safe_mime,
            is_public=True,
            group_id=ad.group_id,
            uploaded_by=uploaded_by,
            ip_address=ip_address,
            user_agent=user_agent,
            base_url=base_url,
            object_key=object_key,
        )

        ad.cover_image_object_key = object_key
        ad.cover_image_url = media.url
        ad.cover_image_thumb_url = media.thumb_url or media.url
        if not ad.media_url:
            ad.media_url = media.url

        if previous_key:
            await self._delete_object_best_effort(previous_key)

        return media.url

    async def upload_large(
        self,
        ad: Advertisement,
        *,
        file_name: str | None,
        content: bytes,
        mime_type: str | None,
        uploaded_by: uuid.UUID | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        base_url: str | None = None,
    ) -> str:
        """Upload or replace advertisement large image (max 5MB, 1200x1800)."""
        if len(content) > MAX_LARGE_IMAGE_SIZE:
            raise BadRequestException(
                "Large image is larger than 5MB limit",
                "LARGE_IMAGE_TOO_LARGE",
            )

        safe_name, safe_mime = validate_image_upload(
            file_name, mime_type, content, error_code="INVALID_LARGE_IMAGE"
        )
        object_key = LARGE_OBJECT_KEY_TEMPLATE.format(
            ad_id=ad.id,
            unique=uuid.uuid4().hex,
            suffix=MIME_SUFFIX[safe_mime],
        )
        previous_key = (ad.large_image_object_key or "").strip() or None

        media = await MediaService(self.session, storage=self.storage).upload(
            owner_type="advertisement",
            owner_id=ad.id,
            file_name=safe_name,
            content=content,
            mime_type=safe_mime,
            is_public=True,
            group_id=ad.group_id,
            uploaded_by=uploaded_by,
            ip_address=ip_address,
            user_agent=user_agent,
            base_url=base_url,
            object_key=object_key,
        )

        ad.large_image_object_key = object_key
        ad.large_image_url = media.url

        if previous_key:
            await self._delete_object_best_effort(previous_key)

        return media.url

    async def remove_cover(self, ad: Advertisement) -> None:
        """Remove advertisement cover image."""
        key = (ad.cover_image_object_key or "").strip() or None
        ad.cover_image_url = None
        ad.cover_image_thumb_url = None
        ad.cover_image_object_key = None
        if key:
            await self._discard_object(key)

    async def remove_large(self, ad: Advertisement) -> None:
        """Remove advertisement large image."""
        key = (ad.large_image_object_key or "").strip() or None
        ad.large_image_url = None
        ad.large_image_object_key = None
        if key:
            await self._discard_object(key)

    async def delete_all_for_ad(self, ad: Advertisement) -> None:
        """Clean up all media objects associated with the advertisement."""
        await self.remove_cover(ad)
        await self.remove_large(ad)

    async def _delete_object_best_effort(self, object_key: str) -> None:
        await self._discard_object(object_key)

    async def _discard_object(self, object_key: str) -> None:
        try:
            self.storage.delete_object(object_key)
        except Exception:
            logger.warning(
                "Could not delete advertisement media object %s",
                object_key,
                exc_info=True,
            )
        media = await MediaRepository(self.session).get_by_object_key(object_key)
        if media is not None:
            await MediaRepository(self.session).delete(media)
