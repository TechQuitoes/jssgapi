from __future__ import annotations

import calendar
import json
import logging
import uuid
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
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
from app.core.scope import assert_group_access, get_admin_scope
from app.integrations.razorpay import (
    create_razorpay_order,
    fetch_razorpay_payment,
    verify_razorpay_payment_signature,
)
from app.models.advertisement import Advertisement
from app.models.advertisement_subscription_plan import AdvertisementSubscriptionPlan
from app.models.group import SocialGroup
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
    AdPlanCreate,
    AdPlanUpdate,
    AdvertisementConfigOut,
    AdvertisementConfigUpdate,
    AdvertisementImageUploadOut,
    GuestAdOrderPayload,
    GuestAdPlanCreate,
    GuestAdPlanUpdate,
    SubscriptionDurationOption,
)
from app.services.audit_service import AuditService
from app.services.media_service import MediaService
from app.services.media_storage import StorageBackend, get_storage
from app.services.receipt_service import ReceiptService
from app.utils.file_upload import MIME_SUFFIX, validate_image_upload

logger = logging.getLogger(__name__)

#: Recommended: 1200 x 628 px (or 1200 x 600), Max 2MB
MAX_COVER_IMAGE_SIZE = 2 * 1024 * 1024
COVER_OBJECT_KEY_TEMPLATE = "advertisements/{ad_id}/cover/{unique}{suffix}"

#: Recommended: 1200 x 1800 px (or 1080 x 1350), Max 5MB
MAX_LARGE_IMAGE_SIZE = 5 * 1024 * 1024
LARGE_OBJECT_KEY_TEMPLATE = "advertisements/{ad_id}/large/{unique}{suffix}"

STANDALONE_OBJECT_KEY_TEMPLATE = (
    "advertisements/uploads/{user_id}/{image_type}/{unique}{suffix}"
)

IST = timezone(timedelta(hours=5, minutes=30))
AD_SETTINGS_KEY = "advertisement_settings"
VALID_PLAN_ROLES = {"ALL", "GUEST", "MEMBER", "GROUP_ADMIN", "SUPER_ADMIN"}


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
    """Compute advertisement campaign end datetime from plan duration."""
    if (duration_type or "MONTHS").upper() == "DAYS":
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


def parse_end_datetime(raw: str | datetime | date | None) -> datetime | None:
    """Parse optional end_date into UTC (date-only values map to end-of-day IST)."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, datetime):
        parsed = raw if raw.tzinfo is not None else raw.replace(tzinfo=IST)
        return parsed.astimezone(UTC)
    if isinstance(raw, date):
        return datetime.combine(raw, time(23, 59, 59), tzinfo=IST).astimezone(UTC)

    val = raw.strip()
    try:
        if "T" in val or " " in val:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            parsed = dt if dt.tzinfo is not None else dt.replace(tzinfo=IST)
            return parsed.astimezone(UTC)
        d = date.fromisoformat(val)
        return datetime.combine(d, time(23, 59, 59), tzinfo=IST).astimezone(UTC)
    except ValueError as exc:
        raise BadRequestException(
            "Invalid end_date format. Use YYYY-MM-DD or ISO-8601.",
            "INVALID_END_DATE",
        ) from exc


def _derive_months(duration_type: str, duration_value: int) -> int:
    if (duration_type or "MONTHS").upper() == "MONTHS":
        return max(1, duration_value)
    return max(0, duration_value // 30)


def _validate_mobile_number(mobile_number: str) -> str:
    cleaned = (mobile_number or "").strip()
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    if len(digits) < 10 or len(digits) > 15:
        raise BadRequestException(
            "Enter a valid 10-digit mobile number.",
            "INVALID_MOBILE_NUMBER",
        )
    return cleaned


def _plan_to_option(
    plan: AdvertisementSubscriptionPlan | GuestAdvertisementPlan,
    *,
    role_override: str | None = None,
) -> SubscriptionDurationOption:
    target_role = role_override or getattr(plan, "target_role", "ALL") or "ALL"
    duration_type = getattr(plan, "duration_type", "MONTHS") or "MONTHS"
    duration_value = int(getattr(plan, "duration_value", None) or plan.months or 1)
    desc = plan.description
    if not desc:
        if duration_type == "DAYS":
            desc = f"{duration_value} day advertisement subscription"
        else:
            desc = f"{duration_value} month advertisement subscription"
    return SubscriptionDurationOption(
        id=plan.id,
        target_role=target_role,
        duration_type=duration_type,
        duration_value=duration_value,
        months=int(plan.months),
        label=plan.label,
        description=desc,
        price=plan.price,
        currency=plan.currency or "INR",
        sort_order=int(getattr(plan, "sort_order", 0) or 0),
        is_active=bool(plan.is_active),
        is_default=bool(plan.is_default),
    )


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

    # ── Advertisement Config (Payment Mode Toggle) ─────────────────────

    async def _ensure_app_settings_table(self) -> None:
        await self.session.execute(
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

    async def get_config(self) -> AdvertisementConfigOut:
        settings = get_settings()
        defaults: dict[str, Any] = {
            "payment_mode": "TEST_BYPASS",
            "require_approval": True,
        }
        try:
            row = (
                await self.session.execute(
                    text("SELECT value FROM app_settings WHERE key = :k LIMIT 1"),
                    {"k": AD_SETTINGS_KEY},
                )
            ).scalar_one_or_none()
            if row:
                if isinstance(row, dict):
                    defaults.update(row)
                elif isinstance(row, str):
                    defaults.update(json.loads(row))
        except Exception:
            await self.session.rollback()

        mode = str(defaults.get("payment_mode") or "TEST_BYPASS").upper()
        if mode not in ("TEST_BYPASS", "RAZORPAY"):
            mode = "TEST_BYPASS"
        razorpay_enabled = mode == "RAZORPAY"
        return AdvertisementConfigOut(
            payment_mode=mode,  # type: ignore[arg-type]
            razorpay_enabled=razorpay_enabled,
            require_approval=bool(defaults.get("require_approval", True)),
            razorpay_key_id=(settings.razorpay_key_id or "") if razorpay_enabled else None,
        )

    async def update_config(
        self,
        data: AdvertisementConfigUpdate,
        *,
        user_id: uuid.UUID | None = None,
    ) -> AdvertisementConfigOut:
        current = await self.get_config()
        next_mode = current.payment_mode
        if data.payment_mode is not None:
            next_mode = data.payment_mode
        elif data.razorpay_enabled is not None:
            next_mode = "RAZORPAY" if data.razorpay_enabled else "TEST_BYPASS"

        next_require_approval = (
            data.require_approval
            if data.require_approval is not None
            else current.require_approval
        )
        payload = {
            "payment_mode": next_mode,
            "require_approval": bool(next_require_approval),
        }

        await self._ensure_app_settings_table()
        await self.session.execute(
            text(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (:k, CAST(:val AS jsonb), now())
                ON CONFLICT (key) DO UPDATE
                SET value = EXCLUDED.value, updated_at = now()
                """
            ),
            {"k": AD_SETTINGS_KEY, "val": json.dumps(payload)},
        )
        await AuditService(self.session).log(
            AuditAction.ADVERTISEMENT_CONFIG_UPDATE,
            user_id=user_id,
            entity_type="app_settings",
            details=payload,
        )
        await self.session.flush()
        return await self.get_config()

    # ── Subscription & Role-Based Plan Management ──────────────────────

    async def list_subscription_plans(
        self,
        *,
        active_only: bool = True,
        target_role: str | None = None,
        allow_fallback: bool = True,
    ) -> list[SubscriptionDurationOption]:
        norm_role = (target_role or "ALL").strip().upper()
        if norm_role not in VALID_PLAN_ROLES:
            norm_role = "ALL"

        if norm_role == "GUEST":
            guest_plans = await self.list_guest_plans(active_only=active_only)
            return [_plan_to_option(p, role_override="GUEST") for p in guest_plans]

        plans = await self.plans.list_for_role(
            norm_role, active_only=active_only, allow_fallback=allow_fallback
        )
        return [_plan_to_option(p) for p in plans]

    async def list_all_plans(
        self, *, active_only: bool = False, target_role: str | None = None
    ) -> list[SubscriptionDurationOption]:
        if target_role:
            norm = target_role.strip().upper()
            if norm not in VALID_PLAN_ROLES:
                raise BadRequestException(
                    f"Invalid target_role: {target_role}", "INVALID_TARGET_ROLE"
                )
            return await self.list_subscription_plans(
                active_only=active_only, target_role=norm, allow_fallback=False
            )

        sub_plans = await self.plans.list_plans(active_only=active_only)
        guest_plans = await self.list_guest_plans(active_only=active_only)
        options = [_plan_to_option(p) for p in sub_plans]
        options.extend(_plan_to_option(p, role_override="GUEST") for p in guest_plans)
        return options

    async def get_subscription_plan(
        self, months: int, *, target_role: str = "ALL"
    ) -> AdvertisementSubscriptionPlan:
        plan = await self.plans.get_by_months(
            months, target_role=target_role, allow_fallback=True
        )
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
        self,
        updates: list[tuple[int, Decimal, str | None, uuid.UUID | None]],
        *,
        default_target_role: str = "ALL",
    ) -> list[SubscriptionDurationOption]:
        plans: list[AdvertisementSubscriptionPlan] = []
        seen: set[tuple[str, int, str]] = set()
        for months, price, row_role, plan_id in updates:
            effective_role = (row_role or default_target_role or "ALL").upper()
            dedup_key = (effective_role, months, str(plan_id or ""))
            if dedup_key in seen:
                raise BadRequestException(
                    f"Duplicate price update for {months} month(s)",
                    "DUPLICATE_SUBSCRIPTION_PLAN",
                )
            seen.add(dedup_key)

            plan: AdvertisementSubscriptionPlan | None = None
            if plan_id is not None:
                plan = await self.plans.get_by_id(plan_id)
            else:
                plan = await self.plans.get_by_months(
                    months, target_role=effective_role, allow_fallback=False
                )
            if plan is None:
                raise NotFoundException("Advertisement subscription plan", str(months))
            if price <= 0:
                raise BadRequestException(
                    "Subscription price must be greater than zero",
                    "INVALID_SUBSCRIPTION_PRICE",
                )
            plan.price = Decimal(str(price)).quantize(Decimal("0.01"))
            plans.append(plan)
        await self.session.flush()
        for plan in plans:
            await self.session.refresh(plan)
        return [_plan_to_option(p) for p in plans]

    async def create_plan(
        self, data: AdPlanCreate, *, user_id: uuid.UUID | None = None
    ) -> SubscriptionDurationOption:
        if data.target_role == "GUEST":
            guest_plan = await self.create_guest_plan(
                GuestAdPlanCreate(
                    label=data.label,
                    description=data.description,
                    duration_type=data.duration_type,
                    duration_value=data.duration_value,
                    price=data.price,
                    currency=data.currency,
                    sort_order=data.sort_order,
                    is_active=data.is_active,
                    is_default=data.is_default,
                ),
                user_id=user_id,
            )
            return _plan_to_option(guest_plan, role_override="GUEST")

        if data.is_default:
            await self.plans.clear_default_except(target_role=data.target_role)

        months_val = _derive_months(data.duration_type, data.duration_value)
        plan = await self.plans.create(
            target_role=data.target_role,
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
            AuditAction.ADVERTISEMENT_PRICING_UPDATE,
            user_id=user_id,
            entity_type="advertisement_subscription_plan",
            entity_id=plan.id,
            details={
                "action": "create",
                "target_role": plan.target_role,
                "label": plan.label,
                "price": str(plan.price),
            },
        )
        return _plan_to_option(plan)

    async def update_plan(
        self,
        plan_id: uuid.UUID,
        data: AdPlanUpdate,
        *,
        user_id: uuid.UUID | None = None,
    ) -> SubscriptionDurationOption:
        sub_plan = await self.plans.get_by_id(plan_id)
        if sub_plan is None:
            guest_plan = await self.guest_plans.get_by_id(plan_id)
            if guest_plan is None:
                raise NotFoundException("Advertisement plan", str(plan_id))
            updated_guest = await self.update_guest_plan(
                plan_id,
                GuestAdPlanUpdate(
                    label=data.label,
                    description=data.description,
                    duration_type=data.duration_type,
                    duration_value=data.duration_value,
                    price=data.price,
                    sort_order=data.sort_order,
                    is_active=data.is_active,
                    is_default=data.is_default,
                ),
                user_id=user_id,
            )
            return _plan_to_option(updated_guest, role_override="GUEST")

        dump = data.model_dump(exclude_unset=True)
        if "target_role" in dump and dump["target_role"] == "GUEST":
            raise BadRequestException(
                "Guest plans are managed separately and cannot be reassigned from non-guest plans.",
                "INVALID_ROLE_TRANSFER",
            )

        effective_role = dump.get("target_role") or sub_plan.target_role
        if dump.get("is_default") is True:
            await self.plans.clear_default_except(
                target_role=effective_role, keep_id=sub_plan.id
            )

        if "target_role" in dump and dump["target_role"] is not None:
            sub_plan.target_role = dump["target_role"]
        if "label" in dump and dump["label"] is not None:
            sub_plan.label = dump["label"].strip()
        if "description" in dump:
            sub_plan.description = (
                dump["description"].strip() if dump["description"] else None
            )
        if "duration_type" in dump and dump["duration_type"] is not None:
            sub_plan.duration_type = dump["duration_type"]
        if "duration_value" in dump and dump["duration_value"] is not None:
            sub_plan.duration_value = int(dump["duration_value"])
        if "duration_type" in dump or "duration_value" in dump:
            sub_plan.months = _derive_months(
                sub_plan.duration_type, sub_plan.duration_value
            )
        if "price" in dump and dump["price"] is not None:
            sub_plan.price = Decimal(str(dump["price"])).quantize(Decimal("0.01"))
        if "sort_order" in dump and dump["sort_order"] is not None:
            sub_plan.sort_order = int(dump["sort_order"])
        if "is_active" in dump and dump["is_active"] is not None:
            sub_plan.is_active = bool(dump["is_active"])
        if "is_default" in dump and dump["is_default"] is not None:
            sub_plan.is_default = bool(dump["is_default"])
        sub_plan.updated_by = user_id

        await self.session.flush()
        await self.session.refresh(sub_plan)
        await AuditService(self.session).log(
            AuditAction.ADVERTISEMENT_PRICING_UPDATE,
            user_id=user_id,
            entity_type="advertisement_subscription_plan",
            entity_id=sub_plan.id,
            details={
                "action": "update",
                "target_role": sub_plan.target_role,
                "label": sub_plan.label,
                "price": str(sub_plan.price),
            },
        )
        return _plan_to_option(sub_plan)

    async def delete_plan(
        self, plan_id: uuid.UUID, *, user_id: uuid.UUID | None = None
    ) -> dict[str, object]:
        sub_plan = await self.plans.get_by_id(plan_id)
        if sub_plan is None:
            return await self.delete_guest_plan(plan_id, user_id=user_id)

        used_count = (
            await self.session.execute(
                select(func.count(Advertisement.id)).where(
                    Advertisement.subscription_plan_id == sub_plan.id
                )
            )
        ).scalar_one()
        if used_count > 0:
            sub_plan.is_active = False
            sub_plan.is_default = False
            sub_plan.updated_by = user_id
            await self.session.flush()
            return {"deleted": False, "deactivated": True, "id": str(sub_plan.id)}

        await self.plans.delete(sub_plan)
        await AuditService(self.session).log(
            AuditAction.ADVERTISEMENT_PRICING_UPDATE,
            user_id=user_id,
            entity_type="advertisement_subscription_plan",
            entity_id=plan_id,
            details={"action": "delete", "label": sub_plan.label},
        )
        return {"deleted": True, "deactivated": False, "id": str(plan_id)}

    # ── Guest Advertisement Plans (Separate from Group/Member Plans) ────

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
            details={
                "action": "create",
                "label": plan.label,
                "price": str(plan.price),
            },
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
            plan.description = (
                dump["description"].strip() if dump["description"] else None
            )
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
            details={
                "action": "update",
                "label": plan.label,
                "price": str(plan.price),
            },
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

    # ── Plan Resolution for Booking (All Roles) ────────────────────────

    async def resolve_plan_for_booking(
        self,
        *,
        user_role: str,
        plan_id: uuid.UUID | None = None,
        subscription_plan_id: uuid.UUID | None = None,
        guest_plan_id: uuid.UUID | None = None,
        subscription_months: int | None = None,
        requested_amount: Decimal | float | None = None,
    ) -> tuple[AdvertisementSubscriptionPlan | GuestAdvertisementPlan, bool]:
        """Resolve an active advertisement plan strictly matching the caller's role."""
        norm_role = (user_role or "MEMBER").strip().upper()
        chosen_id = guest_plan_id or plan_id or subscription_plan_id

        if norm_role == RoleName.GUEST.value:
            plan: GuestAdvertisementPlan | None = None
            if chosen_id is not None:
                plan = await self.get_guest_plan(chosen_id, require_active=True)
            elif subscription_months is not None:
                active_guest_plans = await self.list_guest_plans(active_only=True)
                for candidate in active_guest_plans:
                    if (
                        candidate.duration_type == "MONTHS"
                        and candidate.duration_value == subscription_months
                    ) or candidate.months == subscription_months:
                        plan = candidate
                        break
                if plan is None:
                    raise BadRequestException(
                        "Select a valid guest advertisement plan",
                        "INVALID_GUEST_PLAN",
                    )
            else:
                plan = await self.guest_plans.get_default()
                if plan is None:
                    raise BadRequestException(
                        "No active guest advertisement plans configured.",
                        "NO_GUEST_PLANS",
                    )

            self._verify_requested_amount(plan.price, requested_amount)
            return plan, True

        # Non-guest roles: MEMBER, GROUP_ADMIN, SUPER_ADMIN
        role_plans = await self.plans.list_for_role(
            norm_role, active_only=True, allow_fallback=True
        )
        sub_plan: AdvertisementSubscriptionPlan | None = None

        if chosen_id is not None:
            candidate = await self.plans.get_by_id(chosen_id)
            if candidate is None or not candidate.is_active:
                raise BadRequestException(
                    "Select a valid advertisement subscription plan",
                    "INVALID_SUBSCRIPTION_PLAN",
                )
            if candidate.target_role not in (norm_role, "ALL"):
                raise ForbiddenException(
                    "Selected plan is not available for your user role."
                )
            sub_plan = candidate
        elif subscription_months is not None:
            for candidate in role_plans:
                if (
                    candidate.duration_type == "MONTHS"
                    and candidate.duration_value == subscription_months
                ) or candidate.months == subscription_months:
                    sub_plan = candidate
                    break
            if sub_plan is None:
                raise BadRequestException(
                    "Select a valid advertisement subscription plan",
                    "INVALID_SUBSCRIPTION_PLAN",
                )
        else:
            for candidate in role_plans:
                if candidate.is_default:
                    sub_plan = candidate
                    break
            if sub_plan is None and role_plans:
                sub_plan = role_plans[0]
            if sub_plan is None:
                raise BadRequestException(
                    "No active advertisement plans configured for your role.",
                    "NO_SUBSCRIPTION_PLANS",
                )

        self._verify_requested_amount(sub_plan.price, requested_amount)
        return sub_plan, False

    @staticmethod
    def _verify_requested_amount(
        expected_price: Decimal, requested_amount: Decimal | float | None
    ) -> None:
        if requested_amount is None:
            return
        requested = Decimal(str(requested_amount)).quantize(Decimal("0.01"))
        expected = Decimal(str(expected_price)).quantize(Decimal("0.01"))
        if requested != expected:
            raise BadRequestException(
                "Subscription price has changed. Refresh the plans and try again.",
                "SUBSCRIPTION_PRICE_CHANGED",
            )

    # ── Standalone Image Upload (for 3-step Booking Form) ──────────────

    async def upload_standalone_image(
        self,
        *,
        user_id: uuid.UUID,
        image_type: str,
        file_name: str | None,
        content: bytes,
        mime_type: str | None,
        group_id: uuid.UUID | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        base_url: str | None = None,
    ) -> AdvertisementImageUploadOut:
        kind = (image_type or "cover").strip().lower()
        if kind not in ("cover", "large", "cover_image", "large_image"):
            raise BadRequestException(
                "image_type must be 'cover' or 'large'.",
                "INVALID_IMAGE_TYPE",
            )
        is_cover = kind.startswith("cover")
        max_size = MAX_COVER_IMAGE_SIZE if is_cover else MAX_LARGE_IMAGE_SIZE
        max_mb = 2 if is_cover else 5
        err_prefix = "COVER_IMAGE" if is_cover else "LARGE_IMAGE"

        if not content:
            raise BadRequestException(
                "Uploaded image is empty.", f"{err_prefix}_EMPTY"
            )
        if len(content) > max_size:
            raise BadRequestException(
                f"{'Cover' if is_cover else 'Large'} image is larger than {max_mb}MB limit",
                f"{err_prefix}_TOO_LARGE",
            )

        safe_name, safe_mime = validate_image_upload(
            file_name,
            mime_type,
            content,
            error_code=f"INVALID_{err_prefix}",
        )
        object_key = STANDALONE_OBJECT_KEY_TEMPLATE.format(
            user_id=user_id,
            image_type="cover" if is_cover else "large",
            unique=uuid.uuid4().hex,
            suffix=MIME_SUFFIX[safe_mime],
        )

        media = await MediaService(self.session, storage=self.storage).upload(
            owner_type="advertisement_upload",
            owner_id=user_id,
            file_name=safe_name,
            content=content,
            mime_type=safe_mime,
            is_public=True,
            group_id=group_id,
            uploaded_by=user_id,
            ip_address=ip_address,
            user_agent=user_agent,
            base_url=base_url,
            object_key=object_key,
        )
        return AdvertisementImageUploadOut(
            url=media.url,
            thumb_url=media.thumb_url or media.url,
            cover_image_url=media.url if is_cover else None,
            large_image_url=media.url if not is_cover else None,
            image_type="cover" if is_cover else "large",
            media_id=media.id,
        )

    # ── Image Validation & Order Helpers ───────────────────────────────

    def _validate_ad_images(
        self,
        *,
        cover_file_name: str | None = None,
        cover_content: bytes | None = None,
        cover_mime_type: str | None = None,
        cover_image_url: str | None = None,
        large_file_name: str | None = None,
        large_content: bytes | None = None,
        large_mime_type: str | None = None,
        large_image_url: str | None = None,
        require_cover: bool = True,
        require_large: bool = True,
    ) -> None:
        has_cover = bool(cover_content) or bool((cover_image_url or "").strip())
        has_large = bool(large_content) or bool((large_image_url or "").strip())

        if require_cover and not has_cover:
            raise BadRequestException(
                "Cover image is required.", "COVER_IMAGE_REQUIRED"
            )
        if require_large and not has_large:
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

    def _workflow_for_ad(self, ad: Advertisement) -> str:
        if (ad.advertiser_type or "").upper() == RoleName.GUEST.value:
            return PaymentWorkflow.GUEST_ADVERTISEMENT.value
        return PaymentWorkflow.ADVERTISEMENT_SUBSCRIPTION.value

    def _create_razorpay_order_for_ad(
        self,
        ad: Advertisement,
        *,
        amount: Decimal,
        user_id: uuid.UUID,
        extra_meta: dict[str, Any] | None = None,
        plan_label_override: str | None = None,
    ) -> tuple[dict, Payment]:
        workflow = self._workflow_for_ad(ad)
        prefix = "gad" if workflow == PaymentWorkflow.GUEST_ADVERTISEMENT.value else "ad"
        receipt_ref = f"{prefix}_{str(ad.id)[:12]}_{uuid.uuid4().hex[:4]}"
        notes = {
            "workflow": workflow,
            "advertisement_id": str(ad.id),
            "user_id": str(user_id),
            "guest_user_id": str(user_id),
            "advertiser_type": ad.advertiser_type,
            "person_name": (ad.person_name or "Advertiser")[:50],
            "mobile_number": (ad.mobile_number or "")[:20],
            "title": (ad.title or "Advertisement")[:50],
        }
        rzp_order = create_razorpay_order(
            amount=amount,
            currency=ad.currency or "INR",
            receipt=receipt_ref,
            notes=notes,
        )
        meta: dict[str, Any] = {
            "workflow": workflow,
            "advertisement_id": str(ad.id),
            "title": ad.title,
            "person_name": ad.person_name,
            "mobile_number": ad.mobile_number,
            "user_id": str(user_id),
            "advertiser_type": ad.advertiser_type,
            "plan_label": plan_label_override or ad.plan_label,
        }
        if extra_meta:
            meta.update(extra_meta)
        payment = Payment(
            member_id=None,
            group_id=ad.group_id,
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
            workflow=workflow,
            created_by=user_id,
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

    # ── Unified 3-Step Booking Submission (All Roles + Test Bypass) ────

    async def submit_advertisement_booking(
        self,
        *,
        current_user: User,
        title: str,
        person_name: str | None = None,
        mobile_number: str | None = None,
        group_id: uuid.UUID | None = None,
        start_date: str | datetime | date | None = None,
        end_date: str | datetime | date | None = None,
        plan_id: uuid.UUID | None = None,
        subscription_plan_id: uuid.UUID | None = None,
        guest_plan_id: uuid.UUID | None = None,
        subscription_months: int | None = None,
        requested_amount: Decimal | float | None = None,
        cover_image_url: str | None = None,
        cover_image_thumb_url: str | None = None,
        large_image_url: str | None = None,
        cover_file_name: str | None = None,
        cover_content: bytes | None = None,
        cover_mime_type: str | None = None,
        large_file_name: str | None = None,
        large_content: bytes | None = None,
        large_mime_type: str | None = None,
        description: str | None = None,
        target_url: str | None = None,
        placement: str = "HOME_BANNER",
        require_large_image: bool = False,
        force_test_submit: bool = False,
        ip_address: str | None = None,
        user_agent: str | None = None,
        base_url: str | None = None,
    ) -> tuple[Advertisement, GuestAdOrderPayload | None, str]:
        role = resolve_role_name(current_user.role.name) if current_user.role else None
        user_role = role.value if role else RoleName.MEMBER.value

        clean_title = (title or "").strip()
        clean_name = (person_name or current_user.full_name or "").strip()
        if not clean_title:
            raise BadRequestException(
                "Advertisement title is required.", "TITLE_REQUIRED"
            )
        if not clean_name:
            raise BadRequestException(
                "Advertiser name is required.", "PERSON_NAME_REQUIRED"
            )
        raw_mobile = mobile_number or current_user.phone_number or ""
        clean_mobile = _validate_mobile_number(raw_mobile)

        self._validate_ad_images(
            cover_file_name=cover_file_name,
            cover_content=cover_content,
            cover_mime_type=cover_mime_type,
            cover_image_url=cover_image_url,
            large_file_name=large_file_name,
            large_content=large_content,
            large_mime_type=large_mime_type,
            large_image_url=large_image_url,
            require_cover=True,
            require_large=require_large_image,
        )

        # Optional Jain Social Group (Guests never belong to a group)
        effective_group_id: uuid.UUID | None = None
        if user_role != RoleName.GUEST.value and group_id is not None:
            group_row = await self.session.get(SocialGroup, group_id)
            if group_row is None or group_row.is_deleted:
                raise BadRequestException(
                    "Selected social group was not found.", "INVALID_GROUP"
                )
            effective_group_id = group_row.id

        plan, is_guest_plan = await self.resolve_plan_for_booking(
            user_role=user_role,
            plan_id=plan_id,
            subscription_plan_id=subscription_plan_id,
            guest_plan_id=guest_plan_id,
            subscription_months=subscription_months,
            requested_amount=requested_amount,
        )

        start_dt = parse_start_datetime(start_date)
        computed_end = compute_campaign_end(
            start_dt,
            getattr(plan, "duration_type", "MONTHS"),
            int(getattr(plan, "duration_value", None) or plan.months or 1),
        )
        explicit_end = parse_end_datetime(end_date)
        end_dt = explicit_end if explicit_end is not None else computed_end
        if end_dt < start_dt:
            raise BadRequestException(
                "End date must be on or after start date.",
                "INVALID_DATE_RANGE",
            )

        plan_price = Decimal(str(plan.price)).quantize(Decimal("0.01"))
        if plan_price <= Decimal("0"):
            raise BadRequestException(
                "Plan price must be greater than zero.",
                "INVALID_PLAN_PRICE",
            )

        config = await self.get_config()
        effective_payment_mode = config.payment_mode
        if force_test_submit:
            if (
                config.payment_mode != "TEST_BYPASS"
                and user_role != RoleName.SUPER_ADMIN.value
            ):
                raise ForbiddenException(
                    "Test bypass submission is disabled because live Razorpay mode is active."
                )
            effective_payment_mode = "TEST_BYPASS"

        now_dt = _now_utc()
        is_test_bypass = effective_payment_mode == "TEST_BYPASS"

        clean_cover_url = (cover_image_url or "").strip() or None
        clean_cover_thumb = (cover_image_thumb_url or "").strip() or clean_cover_url
        clean_large_url = (large_image_url or "").strip() or None

        ad = await self.ads.create(
            advertiser_id=current_user.id,
            advertiser_type=user_role,
            group_id=effective_group_id,
            title=clean_title,
            person_name=clean_name,
            mobile_number=clean_mobile,
            description=description.strip() if description else None,
            media_url=clean_cover_url or clean_large_url,
            cover_image_url=clean_cover_url,
            cover_image_thumb_url=clean_cover_thumb,
            large_image_url=clean_large_url,
            placement=placement or "HOME_BANNER",
            start_date=start_dt,
            end_date=end_dt,
            target_url=target_url.strip() if target_url else None,
            amount=plan_price,
            subscription_months=int(plan.months),
            subscription_plan_id=None if is_guest_plan else plan.id,
            guest_plan_id=plan.id if is_guest_plan else None,
            guest_plan_label=plan.label,
            currency=plan.currency or "INR",
            purchased_at=now_dt if is_test_bypass else None,
            submitted_at=now_dt if is_test_bypass else None,
            subscription_start_date=start_dt,
            subscription_expiry_date=computed_end,
            status=(
                AdvertisementStatus.PENDING_APPROVAL.value
                if is_test_bypass
                else AdvertisementStatus.DRAFT.value
            ),
            is_active=False,
            payment_status=(
                "TEST_BYPASS" if is_test_bypass else PaymentStatus.PENDING.value
            ),
            payment_mode=effective_payment_mode,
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

        order_payload: GuestAdOrderPayload | None = None
        audit_details: dict[str, Any] = {
            "title": ad.title,
            "advertiser_type": user_role,
            "plan_id": str(plan.id),
            "plan_label": plan.label,
            "amount": str(plan_price),
            "payment_mode": effective_payment_mode,
        }

        if not is_test_bypass:
            rzp_order, payment = self._create_razorpay_order_for_ad(
                ad, amount=plan_price, user_id=current_user.id
            )
            await self.session.flush()
            ad.payment_id = payment.id
            ad.payment_status = PaymentStatus.PENDING.value
            order_payload = self._order_payload(ad, payment, rzp_order)
            audit_details["razorpay_order_id"] = rzp_order["id"]

        audit_action = (
            AuditAction.GUEST_ADVERTISEMENT_SUBMIT
            if user_role == RoleName.GUEST.value
            else AuditAction.ADVERTISEMENT_SUBMIT
        )
        await AuditService(self.session).log(
            audit_action,
            user_id=current_user.id,
            entity_type="advertisement",
            entity_id=ad.id,
            details=audit_details,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await self.session.flush()
        await self.session.refresh(ad)

        return ad, order_payload, effective_payment_mode

    # ── Guest Ad Submission Wrapper (Backward Compatible) ──────────────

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
        force_test_submit: bool = False,
        ip_address: str | None = None,
        user_agent: str | None = None,
        base_url: str | None = None,
    ) -> tuple[Advertisement, GuestAdOrderPayload | None, str]:
        return await self.submit_advertisement_booking(
            current_user=current_user,
            title=title,
            person_name=person_name,
            mobile_number=mobile_number,
            group_id=None,
            start_date=start_date,
            guest_plan_id=guest_plan_id,
            cover_file_name=cover_file_name,
            cover_content=cover_content,
            cover_mime_type=cover_mime_type,
            large_file_name=large_file_name,
            large_content=large_content,
            large_mime_type=large_mime_type,
            description=description,
            target_url=target_url,
            placement=placement,
            require_large_image=True,
            force_test_submit=force_test_submit,
            ip_address=ip_address,
            user_agent=user_agent,
            base_url=base_url,
        )

    def _assert_ad_payment_access(
        self, ad: Advertisement, user: User, *, guest_only: bool = False
    ) -> None:
        if guest_only and (ad.advertiser_type or "").upper() != RoleName.GUEST.value:
            raise BadRequestException(
                "This endpoint is only valid for guest advertisements.",
                "NOT_A_GUEST_AD",
            )
        role = resolve_role_name(user.role.name) if user.role else None
        if role is RoleName.SUPER_ADMIN:
            return
        if ad.advertiser_id == user.id:
            return
        if role is RoleName.GROUP_ADMIN and user.group_id and ad.group_id == user.group_id:
            return
        raise ForbiddenException("You can only manage your own advertisements.")

    def _assert_guest_ad_access(self, ad: Advertisement, user: User) -> None:
        self._assert_ad_payment_access(ad, user, guest_only=True)

    async def create_ad_payment_order(
        self,
        advertisement_id: uuid.UUID,
        *,
        current_user: User,
        guest_only: bool = False,
    ) -> GuestAdOrderPayload:
        ad = await self.ads.get_by_id(advertisement_id)
        if ad is None or ad.is_deleted:
            raise NotFoundException("Advertisement", str(advertisement_id))
        self._assert_ad_payment_access(ad, current_user, guest_only=guest_only)

        if (ad.payment_status or "").upper() == "PAID":
            raise BadRequestException(
                "Payment is already completed for this advertisement.",
                "ALREADY_PAID",
            )
        if ad.status == AdvertisementStatus.APPROVED.value and not guest_only:
            # Allow paying an approved group ad created offline in Admin Panel
            pass
        elif ad.status == AdvertisementStatus.APPROVED.value:
            raise BadRequestException(
                "Advertisement is already approved.", "ALREADY_APPROVED"
            )

        amount = Decimal(str(ad.amount or 0)).quantize(Decimal("0.01"))
        if amount <= Decimal("0"):
            raise BadRequestException(
                "Payable amount must be greater than zero.", "INVALID_AMOUNT"
            )

        rzp_order, payment = self._create_razorpay_order_for_ad(
            ad, amount=amount, user_id=current_user.id
        )
        await self.session.flush()

        ad.payment_id = payment.id
        ad.payment_status = PaymentStatus.PENDING.value
        ad.payment_mode = "RAZORPAY"
        await self.session.flush()
        await self.session.refresh(ad)

        return self._order_payload(ad, payment, rzp_order)

    async def create_guest_ad_payment_order(
        self, advertisement_id: uuid.UUID, *, current_user: User
    ) -> GuestAdOrderPayload:
        return await self.create_ad_payment_order(
            advertisement_id, current_user=current_user, guest_only=True
        )

    @staticmethod
    def _parse_payment_meta(payment: Payment) -> dict[str, Any]:
        if not payment.provider_metadata:
            return {}
        try:
            if isinstance(payment.provider_metadata, str):
                parsed = json.loads(payment.provider_metadata)
                return parsed if isinstance(parsed, dict) else {}
            if isinstance(payment.provider_metadata, dict):
                return dict(payment.provider_metadata)
        except Exception:
            pass
        return {}

    @staticmethod
    def _apply_renewal_payload(
        ad: Advertisement,
        renewal: dict[str, Any],
        *,
        now_dt: datetime,
        actor_user_id: uuid.UUID | None,
    ) -> None:
        start_dt = parse_end_datetime(renewal.get("start_date")) or now_dt
        end_dt = parse_end_datetime(renewal.get("end_date")) or start_dt
        plan_uuid = uuid.UUID(str(renewal["plan_id"]))
        is_guest_plan = bool(renewal.get("is_guest_plan"))

        ad.subscription_months = int(renewal.get("months") or 1)
        ad.subscription_plan_id = None if is_guest_plan else plan_uuid
        ad.guest_plan_id = plan_uuid if is_guest_plan else None
        ad.guest_plan_label = renewal.get("plan_label") or ad.guest_plan_label
        ad.amount = Decimal(str(renewal["amount"])).quantize(Decimal("0.01"))
        ad.currency = str(renewal.get("currency") or ad.currency or "INR")
        ad.start_date = start_dt
        ad.end_date = end_dt
        ad.subscription_start_date = start_dt
        ad.subscription_expiry_date = end_dt
        ad.purchased_at = now_dt
        ad.submitted_at = now_dt
        ad.rejection_reason = None

        require_approval = bool(renewal.get("require_approval", True))
        if require_approval:
            ad.status = AdvertisementStatus.PENDING_APPROVAL.value
            ad.is_active = False
            ad.approved_by = None
            ad.approved_at = None
        else:
            ad.status = AdvertisementStatus.APPROVED.value
            ad.is_active = True
            ad.approved_by = actor_user_id
            ad.approved_at = now_dt

    async def complete_ad_payment(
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
        """Idempotently mark Ad payment as PAID and move DRAFT/renewed ad into PENDING_APPROVAL."""
        now_dt = _now_utc()
        is_guest = (ad.advertiser_type or "").upper() == RoleName.GUEST.value
        workflow = self._workflow_for_ad(ad)
        meta = self._parse_payment_meta(payment)
        is_renewal = meta.get("action") == "renew" and isinstance(
            meta.get("renewal"), dict
        )
        already_paid = (
            (ad.payment_status or "").upper() == "PAID"
            and payment.status == PaymentStatus.SUCCESS.value
            and ad.payment_id == payment.id
            and (not is_renewal or bool(meta.get("renewal_applied")))
        )

        if not already_paid:
            payment.status = PaymentStatus.SUCCESS.value
            payment.provider_reference = razorpay_payment_id
            payment.paid_at = payment.paid_at or now_dt

            if payment_method:
                meta["payment_method"] = payment_method
            if gateway_response:
                meta["razorpay_payment"] = gateway_response
            if is_renewal:
                meta["renewal_applied"] = True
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
                    transaction_type=(
                        "GUEST_AD_PAYMENT_CAPTURED"
                        if is_guest
                        else "AD_PAYMENT_CAPTURED"
                    ),
                    status=PaymentStatus.SUCCESS.value,
                    group_id=ad.group_id,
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
            ad.payment_mode = "RAZORPAY"

            if is_renewal:
                self._apply_renewal_payload(
                    ad,
                    meta["renewal"],
                    now_dt=now_dt,
                    actor_user_id=actor_user_id,
                )
            else:
                ad.purchased_at = ad.purchased_at or now_dt
                ad.submitted_at = ad.submitted_at or now_dt
                # CRITICAL: Submitted ad stays PENDING_APPROVAL & inactive until Super Admin approves.
                if ad.status != AdvertisementStatus.APPROVED.value:
                    ad.status = AdvertisementStatus.PENDING_APPROVAL.value
                    ad.is_active = False

            await AuditService(self.session).log(
                AuditAction.PAYMENT_VERIFY,
                user_id=actor_user_id or ad.advertiser_id,
                entity_type="advertisement",
                entity_id=ad.id,
                details={
                    "workflow": workflow,
                    "action": "renew" if is_renewal else "submit",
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
            purpose_prefix = "Guest Advertisement" if is_guest else "Advertisement"
            if is_renewal:
                purpose_prefix = f"{purpose_prefix} Renewal"
            receipt = await ReceiptService(self.session).get_or_create_receipt(
                payment,
                donor_name=ad.person_name,
                donor_phone=ad.mobile_number,
                purpose=f"{purpose_prefix}: {ad.title}",
            )
            receipt_url = receipt.download_url
            receipt_no = receipt.receipt_number or receipt_no
        except Exception as exc:
            logger.warning("Failed to generate ad receipt: %s", exc)

        # Deduplicated notification per order for Super Admin + Advertiser
        try:
            n_stmt = select(Notification.id).where(
                Notification.entity_id == ad.id,
                Notification.notification_type == "AD_PAYMENT",
            )
            if is_renewal and razorpay_order_id:
                n_stmt = n_stmt.where(Notification.data.contains(razorpay_order_id))
            n_check = await self.session.execute(n_stmt.limit(1))
            if n_check.scalar_one_or_none() is None:
                from app.services.notification_service import (
                    create_payment_notification,
                )

                await create_payment_notification(
                    self.session,
                    category="ad_payment",
                    amount=Decimal(str(payment.amount or ad.amount or 0)),
                    group_id=ad.group_id,
                    donor_name=ad.person_name,
                    purpose=f"{'Guest Ad' if is_guest else 'Ad'}: {ad.title}",
                    receipt_no=receipt_no,
                    transaction_id=razorpay_payment_id,
                    order_id=razorpay_order_id,
                    recipient_id=ad.advertiser_id,
                    payment_id=ad.id,
                    sent_at=now_dt,
                    link="/admin/advertisements?tab=guest"
                    if is_guest
                    else "/admin/advertisements?tab=pending",
                )
        except Exception as exc:
            logger.warning("Failed to send ad payment notification: %s", exc)

        await self.session.flush()
        await self.session.refresh(ad)
        return ad, receipt_url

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
        return await self.complete_ad_payment(
            ad=ad,
            payment=payment,
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            payment_method=payment_method,
            gateway_response=gateway_response,
            actor_user_id=actor_user_id,
            ip_address=ip_address,
            user_agent=user_agent,
        )

    async def verify_ad_payment(
        self,
        advertisement_id: uuid.UUID,
        *,
        razorpay_order_id: str,
        razorpay_payment_id: str,
        razorpay_signature: str,
        current_user: User,
        guest_only: bool = False,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> tuple[Advertisement, str | None]:
        ad = await self.ads.get_by_id(advertisement_id)
        if ad is None or ad.is_deleted:
            raise NotFoundException("Advertisement", str(advertisement_id))
        self._assert_ad_payment_access(ad, current_user, guest_only=guest_only)

        payment = await self.payments.get_by_order_id(razorpay_order_id)
        if payment is None and ad.payment_id:
            payment = await self.payments.get_by_id(ad.payment_id)
        if payment is None or payment.order_id != razorpay_order_id:
            raise BadRequestException(
                "Payment order does not match this advertisement.",
                "PAYMENT_ORDER_MISMATCH",
            )
        meta = self._parse_payment_meta(payment)
        meta_ad_id = meta.get("advertisement_id")
        if meta_ad_id is not None and str(meta_ad_id) != str(ad.id):
            raise BadRequestException(
                "Payment order does not match this advertisement.",
                "PAYMENT_ORDER_MISMATCH",
            )
        if meta_ad_id is None and ad.payment_id != payment.id:
            raise BadRequestException(
                "Payment order does not match this advertisement.",
                "PAYMENT_ORDER_MISMATCH",
            )
        if payment.status == PaymentStatus.CANCELLED.value:
            raise BadRequestException(
                "This payment order has been cancelled.",
                "PAYMENT_ORDER_CANCELLED",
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
            return await self.complete_ad_payment(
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

        return await self.complete_ad_payment(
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
        return await self.verify_ad_payment(
            advertisement_id,
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_signature=razorpay_signature,
            current_user=current_user,
            guest_only=True,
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
            raise BadRequestException(
                "Advertisement title is required.", "TITLE_REQUIRED"
            )
        if not clean_name:
            raise BadRequestException(
                "Guest name is required.", "PERSON_NAME_REQUIRED"
            )
        clean_mobile = _validate_mobile_number(mobile_number)

        self._validate_ad_images(
            cover_file_name=cover_file_name,
            cover_content=cover_content,
            cover_mime_type=cover_mime_type,
            large_file_name=large_file_name,
            large_content=large_content,
            large_mime_type=large_mime_type,
            require_cover=False,
            require_large=False,
        )

        plan: GuestAdvertisementPlan | None = None
        if guest_plan_id is not None:
            plan = await self.get_guest_plan(guest_plan_id, require_active=False)

        start_dt = _now_utc()
        if start_date:
            if isinstance(start_date, datetime):
                start_dt = (
                    start_date if start_date.tzinfo else start_date.replace(tzinfo=IST)
                )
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
            parsed_end = parse_end_datetime(end_date)
            end_dt = parsed_end or _add_months(start_dt, 1)
        elif plan is not None:
            end_dt = compute_campaign_end(
                start_dt, plan.duration_type, plan.duration_value
            )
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
            payment_mode="MANUAL",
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

    # ── Cover & Large Image Management ─────────────────────────────────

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

    # ── Draft Deletion & User-Facing Renewal ───────────────────────────

    @staticmethod
    def _is_unpaid_draft(ad: Advertisement) -> bool:
        status_val = (ad.status or "").upper()
        pay_status = (ad.payment_status or "PENDING").upper()
        return (
            status_val == AdvertisementStatus.DRAFT.value
            and pay_status in (PaymentStatus.PENDING.value, PaymentStatus.FAILED.value)
            and not bool(ad.is_active)
        )

    async def _cancel_pending_payments_for_ad(self, ad: Advertisement) -> None:
        """Mark any pending payment orders linked to this advertisement as CANCELLED."""
        pending_payments: list[Payment] = []
        if ad.payment_id:
            linked = await self.payments.get_by_id(ad.payment_id)
            if linked is not None:
                pending_payments.append(linked)

        meta_matches = (
            await self.session.execute(
                select(Payment).where(
                    Payment.status == PaymentStatus.PENDING.value,
                    Payment.workflow.in_(
                        [
                            PaymentWorkflow.ADVERTISEMENT_SUBSCRIPTION.value,
                            PaymentWorkflow.GUEST_ADVERTISEMENT.value,
                        ]
                    ),
                    Payment.provider_metadata.contains(f'"advertisement_id": "{ad.id}"'),
                )
            )
        ).scalars().all()
        seen_ids = {p.id for p in pending_payments}
        for row in meta_matches:
            if row.id not in seen_ids:
                pending_payments.append(row)
                seen_ids.add(row.id)

        for payment in pending_payments:
            if payment.status == PaymentStatus.PENDING.value:
                payment.status = PaymentStatus.CANCELLED.value

    async def cancel_or_delete_advertisement(
        self,
        advertisement_id: uuid.UUID,
        *,
        current_user: User,
        draft_only: bool = False,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        """Delete an ad (Admin) or cancel/delete an owner's own unpaid draft ad."""
        ad = await self.ads.get_by_id(advertisement_id)
        if ad is None or ad.is_deleted:
            raise NotFoundException("Advertisement", str(advertisement_id))

        role = resolve_role_name(current_user.role.name) if current_user.role else None
        is_super_admin = role is RoleName.SUPER_ADMIN
        is_owner = ad.advertiser_id == current_user.id
        is_unpaid_draft = self._is_unpaid_draft(ad)

        if draft_only:
            if not is_owner and not is_super_admin:
                raise ForbiddenException(
                    "You can only delete your own draft advertisements."
                )
            if not is_unpaid_draft:
                raise BadRequestException(
                    "Only unpaid draft advertisements can be deleted.",
                    "ONLY_UNPAID_DRAFT_DELETABLE",
                )
        elif is_super_admin:
            pass
        elif role is RoleName.GROUP_ADMIN:
            if is_owner and is_unpaid_draft:
                pass
            else:
                admin_group_id = await get_admin_scope(self.session, current_user)
                if ad.group_id is not None and ad.group_id == admin_group_id:
                    pass
                elif is_owner:
                    raise BadRequestException(
                        "Only unpaid draft advertisements can be deleted.",
                        "ONLY_UNPAID_DRAFT_DELETABLE",
                    )
                else:
                    raise ForbiddenException("Operation is limited to your own group")
        else:
            if not is_owner:
                raise ForbiddenException(
                    "You can only delete your own draft advertisements."
                )
            if not is_unpaid_draft:
                raise BadRequestException(
                    "Only unpaid draft advertisements can be deleted.",
                    "ONLY_UNPAID_DRAFT_DELETABLE",
                )

        await self._cancel_pending_payments_for_ad(ad)
        await self.delete_all_for_ad(ad)
        await self.ads.delete(ad)
        await AuditService(self.session).log(
            AuditAction.ADVERTISEMENT_DELETE,
            user_id=current_user.id,
            entity_type="advertisement",
            entity_id=ad.id,
            details={"unpaid_draft": is_unpaid_draft},
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await self.session.flush()

    async def _resolve_plan_for_renewal(
        self,
        *,
        caller_role: RoleName | None,
        ad: Advertisement,
        plan_id: uuid.UUID | None,
        subscription_plan_id: uuid.UUID | None,
        guest_plan_id: uuid.UUID | None,
        subscription_months: int | None,
        requested_amount: Decimal | float | None,
    ) -> tuple[AdvertisementSubscriptionPlan | GuestAdvertisementPlan, bool]:
        if caller_role is RoleName.SUPER_ADMIN:
            chosen_id = guest_plan_id or plan_id or subscription_plan_id
            if guest_plan_id is not None:
                plan = await self.get_guest_plan(guest_plan_id, require_active=True)
                self._verify_requested_amount(plan.price, requested_amount)
                return plan, True
            if chosen_id is not None:
                sub_plan = await self.plans.get_by_id(chosen_id)
                if sub_plan is not None and sub_plan.is_active:
                    self._verify_requested_amount(sub_plan.price, requested_amount)
                    return sub_plan, False
                guest_plan = await self.guest_plans.get_by_id(chosen_id)
                if guest_plan is not None and guest_plan.is_active:
                    self._verify_requested_amount(guest_plan.price, requested_amount)
                    return guest_plan, True
                raise BadRequestException(
                    "Select a valid advertisement subscription plan",
                    "INVALID_SUBSCRIPTION_PLAN",
                )
            fallback_role = (ad.advertiser_type or "ALL").strip().upper()
            if fallback_role not in VALID_PLAN_ROLES:
                fallback_role = "ALL"
            return await self.resolve_plan_for_booking(
                user_role=fallback_role,
                subscription_months=subscription_months,
                requested_amount=requested_amount,
            )

        user_role = caller_role.value if caller_role else RoleName.MEMBER.value
        return await self.resolve_plan_for_booking(
            user_role=user_role,
            plan_id=plan_id,
            subscription_plan_id=subscription_plan_id,
            guest_plan_id=guest_plan_id,
            subscription_months=subscription_months,
            requested_amount=requested_amount,
        )

    async def renew_advertisement(
        self,
        advertisement_id: uuid.UUID,
        *,
        current_user: User,
        plan_id: uuid.UUID | None = None,
        subscription_plan_id: uuid.UUID | None = None,
        guest_plan_id: uuid.UUID | None = None,
        subscription_months: int | None = None,
        requested_amount: Decimal | float | None = None,
        start_date: str | datetime | date | None = None,
        payment_method: str | None = None,
        payment_status: str | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> tuple[Advertisement, GuestAdOrderPayload | None, str, bool]:
        """Renew an expired advertisement using server-resolved plan pricing and payment_mode."""
        ad = await self.ads.get_by_id(advertisement_id)
        if ad is None or ad.is_deleted:
            raise NotFoundException("Advertisement", str(advertisement_id))

        caller_role = resolve_role_name(current_user.role.name) if current_user.role else None
        is_owner = ad.advertiser_id == current_user.id
        is_admin_actor = False
        if caller_role is RoleName.SUPER_ADMIN:
            is_admin_actor = True
        elif caller_role is RoleName.GROUP_ADMIN:
            if ad.group_id is not None:
                await assert_group_access(self.session, current_user, ad.group_id)
                is_admin_actor = True
            elif not is_owner:
                raise ForbiddenException("Operation is limited to your own group")
        elif is_owner:
            pass
        else:
            raise ForbiddenException("You can only renew your own advertisements.")

        now_dt = _now_utc()
        expiry_dt = ad.end_date or ad.subscription_expiry_date
        if expiry_dt is not None and expiry_dt.tzinfo is None:
            expiry_dt = expiry_dt.replace(tzinfo=UTC)
        is_expired = ad.status == AdvertisementStatus.EXPIRED.value or (
            ad.status == AdvertisementStatus.APPROVED.value
            and expiry_dt is not None
            and expiry_dt < now_dt
        )
        if not is_expired:
            raise BadRequestException(
                "Only expired advertisements can be renewed.",
                "AD_NOT_EXPIRED",
            )

        plan, is_guest_plan = await self._resolve_plan_for_renewal(
            caller_role=caller_role,
            ad=ad,
            plan_id=plan_id,
            subscription_plan_id=subscription_plan_id,
            guest_plan_id=guest_plan_id,
            subscription_months=subscription_months,
            requested_amount=requested_amount,
        )

        start_dt = parse_start_datetime(start_date)
        end_dt = compute_campaign_end(
            start_dt,
            getattr(plan, "duration_type", "MONTHS"),
            int(getattr(plan, "duration_value", None) or plan.months or 1),
        )
        plan_price = Decimal(str(plan.price)).quantize(Decimal("0.01"))
        if plan_price <= Decimal("0"):
            raise BadRequestException(
                "Plan price must be greater than zero.",
                "INVALID_PLAN_PRICE",
            )

        method_upper = (payment_method or "").strip().upper()
        req_pay_status = (payment_status or "").strip().upper()
        is_admin_manual = is_admin_actor and (
            method_upper in ("CASH", "CHEQUE", "BANK_TRANSFER", "UPI", "WAIVED")
            or req_pay_status == "WAIVED"
        )
        force_razorpay = is_admin_actor and method_upper == "RAZORPAY"

        if is_admin_manual:
            await self._cancel_pending_payments_for_ad(ad)
            is_waived = method_upper == "WAIVED" or req_pay_status == "WAIVED"
            ad.subscription_months = int(plan.months)
            ad.subscription_plan_id = None if is_guest_plan else plan.id
            ad.guest_plan_id = plan.id if is_guest_plan else None
            ad.guest_plan_label = plan.label
            ad.amount = plan_price
            ad.currency = plan.currency or "INR"
            ad.start_date = start_dt
            ad.end_date = end_dt
            ad.subscription_start_date = start_dt
            ad.subscription_expiry_date = end_dt
            ad.purchased_at = now_dt
            ad.submitted_at = now_dt
            ad.payment_mode = "MANUAL"
            ad.payment_status = "WAIVED" if is_waived else "PAID"
            ad.rejection_reason = None
            ad.status = AdvertisementStatus.APPROVED.value
            ad.is_active = True
            ad.approved_by = current_user.id
            ad.approved_at = now_dt

            await AuditService(self.session).log(
                AuditAction.ADVERTISEMENT_UPDATE,
                user_id=current_user.id,
                entity_type="advertisement",
                entity_id=ad.id,
                details={
                    "action": "renew",
                    "payment_mode": "MANUAL",
                    "payment_method": method_upper or "MANUAL",
                    "plan_id": str(plan.id),
                    "plan_label": plan.label,
                    "months": int(plan.months),
                    "amount": str(plan_price),
                },
                ip_address=ip_address,
                user_agent=user_agent,
            )
            await self.session.flush()
            await self.session.refresh(ad)
            return ad, None, "MANUAL", False

        config = await self.get_config()
        if config.payment_mode == "TEST_BYPASS" and not force_razorpay:
            await self._cancel_pending_payments_for_ad(ad)
            ad.subscription_months = int(plan.months)
            ad.subscription_plan_id = None if is_guest_plan else plan.id
            ad.guest_plan_id = plan.id if is_guest_plan else None
            ad.guest_plan_label = plan.label
            ad.amount = plan_price
            ad.currency = plan.currency or "INR"
            ad.start_date = start_dt
            ad.end_date = end_dt
            ad.subscription_start_date = start_dt
            ad.subscription_expiry_date = end_dt
            ad.purchased_at = now_dt
            ad.submitted_at = now_dt
            ad.payment_id = None
            ad.payment_mode = "TEST_BYPASS"
            ad.payment_status = "TEST_BYPASS"
            ad.rejection_reason = None

            if config.require_approval:
                ad.status = AdvertisementStatus.PENDING_APPROVAL.value
                ad.is_active = False
                ad.approved_by = None
                ad.approved_at = None
            else:
                ad.status = AdvertisementStatus.APPROVED.value
                ad.is_active = True
                ad.approved_by = current_user.id
                ad.approved_at = now_dt

            await AuditService(self.session).log(
                AuditAction.ADVERTISEMENT_UPDATE,
                user_id=current_user.id,
                entity_type="advertisement",
                entity_id=ad.id,
                details={
                    "action": "renew",
                    "payment_mode": "TEST_BYPASS",
                    "plan_id": str(plan.id),
                    "plan_label": plan.label,
                    "months": int(plan.months),
                    "amount": str(plan_price),
                    "require_approval": config.require_approval,
                },
                ip_address=ip_address,
                user_agent=user_agent,
            )
            await self.session.flush()
            await self.session.refresh(ad)
            return ad, None, "TEST_BYPASS", config.require_approval

        # RAZORPAY mode: create Razorpay order and store renewal details until verified
        require_approval_after_pay = (
            False if (force_razorpay and caller_role is RoleName.SUPER_ADMIN) else bool(config.require_approval)
        )
        renewal_meta = {
            "plan_id": str(plan.id),
            "is_guest_plan": is_guest_plan,
            "plan_label": plan.label,
            "months": int(plan.months),
            "amount": str(plan_price),
            "currency": plan.currency or "INR",
            "start_date": start_dt.isoformat(),
            "end_date": end_dt.isoformat(),
            "require_approval": require_approval_after_pay,
        }
        rzp_order, payment = self._create_razorpay_order_for_ad(
            ad,
            amount=plan_price,
            user_id=current_user.id,
            extra_meta={"action": "renew", "renewal": renewal_meta},
            plan_label_override=plan.label,
        )
        await self.session.flush()
        order_payload = self._order_payload(ad, payment, rzp_order)

        await AuditService(self.session).log(
            AuditAction.ADVERTISEMENT_UPDATE,
            user_id=current_user.id,
            entity_type="advertisement",
            entity_id=ad.id,
            details={
                "action": "renew_order_created",
                "payment_mode": "RAZORPAY",
                "plan_id": str(plan.id),
                "plan_label": plan.label,
                "amount": str(plan_price),
                "razorpay_order_id": rzp_order["id"],
            },
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await self.session.flush()
        await self.session.refresh(ad)
        return ad, order_payload, "RAZORPAY", require_approval_after_pay
