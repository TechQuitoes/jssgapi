from __future__ import annotations

import calendar
import json
import logging
import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from sqlalchemy import and_, func, or_, select

from app.core.constants import (
    AdvertisementStatus,
    AuditAction,
    PaymentWorkflow,
    RoleName,
    resolve_role_name,
)
from app.core.exceptions import (
    BadRequestException,
    ForbiddenException,
    NotFoundException,
)
from app.core.permissions import Permission
from app.core.responses import created, ok, paginated
from app.core.scope import (
    assert_group_access,
    get_admin_scope,
    resolve_managed_group,
)
from app.dependencies import (
    CurrentUser,
    DBSession,
    OptionalUser,
    require_permission,
)
from app.models.advertisement import Advertisement
from app.models.user import User
from app.repositories.advertisement_repository import AdvertisementRepository
from app.schemas.advertisement import (
    AdPlanCreate,
    AdPlanUpdate,
    AdvertisementApproveRequest,
    AdvertisementBookRequest,
    AdvertisementConfigUpdate,
    AdvertisementCreate,
    AdvertisementManualPaymentRequest,
    AdvertisementOut,
    AdvertisementPaymentLinkRequest,
    AdvertisementPaymentOrderResponse,
    AdvertisementPaymentVerifyRequest,
    AdvertisementRenewRequest,
    AdvertisementSubmitResponse,
    AdvertisementSummaryOut,
    AdvertisementUpdate,
    GuestAdPaymentVerifyOut,
    GuestAdPlanCreate,
    GuestAdPlanOut,
    GuestAdPlanUpdate,
    GuestAdSubmitOut,
    GuestAdSummaryOut,
    SubscriptionPricingUpdate,
)
from app.services.advertisement_service import (
    VALID_PLAN_ROLES,
    AdvertisementService,
    parse_end_datetime,
)
from app.services.audit_service import AuditService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/advertisements", tags=["Advertisements"])

CREATE = Depends(require_permission(Permission.ADVERTISEMENT_CREATE))
SUBMIT = Depends(require_permission(Permission.ADVERTISEMENT_SUBMIT))
APPROVE = Depends(require_permission(Permission.ADVERTISEMENT_APPROVE))
PRICING_MANAGE = Depends(
    require_permission(Permission.ADVERTISEMENT_PRICING_MANAGE)
)
GUEST_SUBMIT = Depends(require_permission(Permission.GUEST_ADVERTISEMENT_SUBMIT))


def _now() -> datetime:
    return datetime.now(UTC)


def _to_utc_datetime(val: datetime | date | str | None) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=UTC)
        return val
    if isinstance(val, date):
        return datetime.combine(val, time.min, tzinfo=UTC)
    if isinstance(val, str):
        return parse_end_datetime(val)
    return None


def _add_months(value: datetime, months: int) -> datetime:
    """Calendar-accurate expiry: 31 Jan + 1 month is the last day of February."""
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def _parse_optional_uuid(raw: str | UUID | None, field_name: str) -> UUID | None:
    if raw is None:
        return None
    if isinstance(raw, UUID):
        return raw
    cleaned = str(raw).strip()
    if not cleaned or cleaned.lower() in ("null", "none", "undefined"):
        return None
    try:
        return UUID(cleaned)
    except ValueError as exc:
        raise BadRequestException(
            f"Invalid UUID format for {field_name}.",
            "INVALID_UUID",
        ) from exc


def _parse_optional_int(raw: Any, field_name: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise BadRequestException(f"Invalid integer for {field_name}.", "INVALID_INT")
    if isinstance(raw, int):
        return raw
    cleaned = str(raw).strip()
    if not cleaned or cleaned.lower() in ("null", "none"):
        return None
    try:
        return int(cleaned)
    except ValueError as exc:
        raise BadRequestException(
            f"Invalid integer for {field_name}.", "INVALID_INT"
        ) from exc


def _parse_optional_decimal(raw: Any, field_name: str) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        return raw
    cleaned = str(raw).strip()
    if not cleaned or cleaned.lower() in ("null", "none"):
        return None
    try:
        return Decimal(cleaned)
    except Exception as exc:
        raise BadRequestException(
            f"Invalid decimal amount for {field_name}.", "INVALID_AMOUNT"
        ) from exc


def _parse_optional_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _user_role_name(user: Any | None) -> RoleName | None:
    if user is None or not getattr(user, "role", None):
        return None
    return resolve_role_name(user.role.name)


async def _assert_ad_image_access(db: DBSession, current_user: CurrentUser, ad: Advertisement) -> None:
    role = _user_role_name(current_user)
    if role is RoleName.SUPER_ADMIN:
        return
    if ad.advertiser_id == current_user.id:
        return
    await assert_group_access(db, current_user, ad.group_id)


async def _resolve_subscription(
    db: DBSession,
    *,
    months: int,
    start_dt: datetime,
    requested_amount: Decimal | float | None,
    user_role: str = "ALL",
    plan_id: UUID | None = None,
) -> tuple[object, datetime]:
    """Resolve the plan and validate the amount server-side."""
    service = AdvertisementService(db)
    plan, _ = await service.resolve_plan_for_booking(
        user_role=user_role,
        plan_id=plan_id,
        subscription_months=months,
        requested_amount=requested_amount,
    )
    return plan, _add_months(start_dt, int(plan.months or months))


# ── Configuration (Payment Mode Toggle) ────────────────────────────────


@router.get("/config")
@router.get("/settings")
async def get_advertisement_config(
    db: DBSession,
    current_user: OptionalUser = None,
):
    """Fetch advertisement module configuration (payment_mode: TEST_BYPASS | RAZORPAY)."""
    _ = current_user
    cfg = await AdvertisementService(db).get_config()
    return ok(
        "Advertisement configuration fetched successfully",
        cfg.model_dump(mode="json"),
    )


@router.put("/config", dependencies=[PRICING_MANAGE])
@router.patch("/config", dependencies=[PRICING_MANAGE])
@router.put("/settings", dependencies=[PRICING_MANAGE])
@router.patch("/settings", dependencies=[PRICING_MANAGE])
async def update_advertisement_config(
    body: AdvertisementConfigUpdate,
    current_user: CurrentUser,
    db: DBSession,
):
    """Update advertisement payment mode (TEST_BYPASS | RAZORPAY) and approval config."""
    cfg = await AdvertisementService(db).update_config(
        body, user_id=current_user.id
    )
    return ok(
        "Advertisement configuration updated successfully",
        cfg.model_dump(mode="json"),
    )


# ── Role-Based Subscription Plans ──────────────────────────────────────


@router.get("/subscription-durations")
async def get_subscription_durations(
    db: DBSession,
    current_user: OptionalUser = None,
    role: str | None = Query(
        default=None,
        description="Super Admin only: inspect plans for ALL, GUEST, MEMBER, GROUP_ADMIN, or SUPER_ADMIN",
    ),
    include_inactive: bool = Query(default=False),
):
    """Return active advertisement subscription plans for the caller's role."""
    caller_role = _user_role_name(current_user)
    is_super_admin = caller_role is RoleName.SUPER_ADMIN

    if include_inactive and not is_super_admin:
        raise ForbiddenException(
            "Only Super Admin can view inactive advertisement plans."
        )

    if role is not None and role.strip():
        requested_role = role.strip().upper()
        if requested_role not in VALID_PLAN_ROLES:
            raise BadRequestException(
                "Invalid role filter. Use ALL, GUEST, MEMBER, GROUP_ADMIN, or SUPER_ADMIN.",
                "INVALID_TARGET_ROLE",
            )
        if not is_super_admin and caller_role and requested_role != caller_role.value:
            raise ForbiddenException(
                "You can only view plans for your own role."
            )
        if not is_super_admin and caller_role is None and requested_role != "ALL":
            raise ForbiddenException("Authentication required to query role plans.")
        target_role = requested_role
        allow_fallback = not include_inactive and not is_super_admin
    elif caller_role is not None:
        target_role = caller_role.value
        allow_fallback = True
    else:
        target_role = "ALL"
        allow_fallback = True

    plans = await AdvertisementService(db).list_subscription_plans(
        active_only=not include_inactive,
        target_role=target_role,
        allow_fallback=allow_fallback,
    )
    return ok(
        "Subscription duration options fetched successfully",
        [p.model_dump(mode="json") for p in plans],
    )


@router.put("/subscription-durations", dependencies=[PRICING_MANAGE])
async def update_subscription_durations(
    body: SubscriptionPricingUpdate,
    current_user: CurrentUser,
    db: DBSession,
):
    """Update plan prices (backward compatible with legacy 1/2/3-month pricing modal)."""
    service = AdvertisementService(db)
    plans = await service.update_subscription_prices(
        [
            (item.months, Decimal(str(item.price)), item.target_role, item.id)
            for item in body.plans
        ],
        default_target_role=body.target_role,
    )
    await AuditService(db).log(
        AuditAction.ADVERTISEMENT_PRICING_UPDATE,
        user_id=current_user.id,
        entity_type="advertisement_subscription_plan",
        details={
            "target_role": body.target_role,
            "prices": {str(plan.months): str(plan.price) for plan in plans},
        },
    )
    await db.flush()
    return ok(
        "Advertisement subscription prices updated successfully",
        [p.model_dump(mode="json") for p in plans],
    )


@router.get("/plans")
async def list_role_plans(
    db: DBSession,
    current_user: OptionalUser = None,
    role: str | None = Query(default=None),
    include_inactive: bool = Query(default=False),
):
    """List advertisement plans. Super Admin can inspect any or all roles."""
    caller_role = _user_role_name(current_user)
    is_super_admin = caller_role is RoleName.SUPER_ADMIN

    if include_inactive and not is_super_admin:
        raise ForbiddenException("Only Super Admin can view inactive plans.")

    service = AdvertisementService(db)
    if is_super_admin and (role or include_inactive):
        items = await service.list_all_plans(
            active_only=not include_inactive,
            target_role=role.strip().upper() if role and role.strip() else None,
        )
    else:
        effective = caller_role.value if caller_role else "ALL"
        items = await service.list_subscription_plans(
            active_only=True, target_role=effective, allow_fallback=True
        )
    return ok(
        "Advertisement plans fetched successfully",
        [item.model_dump(mode="json") for item in items],
    )


@router.post("/plans", status_code=201, dependencies=[PRICING_MANAGE])
async def create_role_plan(
    body: AdPlanCreate,
    current_user: CurrentUser,
    db: DBSession,
):
    """Create an advertisement plan for ALL, GUEST, MEMBER, GROUP_ADMIN, or SUPER_ADMIN."""
    plan = await AdvertisementService(db).create_plan(body, user_id=current_user.id)
    return created(
        "Advertisement plan created successfully",
        plan.model_dump(mode="json"),
    )


@router.put("/plans/{plan_id}", dependencies=[PRICING_MANAGE])
@router.patch("/plans/{plan_id}", dependencies=[PRICING_MANAGE])
async def update_role_plan(
    plan_id: UUID,
    body: AdPlanUpdate,
    current_user: CurrentUser,
    db: DBSession,
):
    """Update a role-based advertisement plan."""
    plan = await AdvertisementService(db).update_plan(
        plan_id, body, user_id=current_user.id
    )
    return ok(
        "Advertisement plan updated successfully",
        plan.model_dump(mode="json"),
    )


@router.delete("/plans/{plan_id}", dependencies=[PRICING_MANAGE])
async def delete_role_plan(
    plan_id: UUID,
    current_user: CurrentUser,
    db: DBSession,
):
    """Delete an unused advertisement plan, or deactivate if referenced by existing ads."""
    result = await AdvertisementService(db).delete_plan(
        plan_id, user_id=current_user.id
    )
    msg = (
        "Plan deactivated because advertisements reference it"
        if result["deactivated"]
        else "Advertisement plan deleted successfully"
    )
    return ok(msg, result)


# ── Summary, Pending Queue & My Advertisements ─────────────────────────


def _apply_advertiser_type_filter(stmt, advertiser_type: str | None):
    if not advertiser_type or not advertiser_type.strip():
        return stmt
    raw = advertiser_type.strip().upper()
    if raw == "ALL":
        return stmt
    if raw in ("NON_GUEST", "GROUP"):
        return stmt.where(Advertisement.advertiser_type != RoleName.GUEST.value)
    parts = [p.strip().upper() for p in raw.split(",") if p.strip()]
    if len(parts) == 1:
        return stmt.where(Advertisement.advertiser_type == parts[0])
    return stmt.where(Advertisement.advertiser_type.in_(parts))


def _apply_status_filter(stmt, status: str | None, now_dt: datetime):
    if not status or not status.strip() or status.strip().upper() == "ALL":
        return stmt
    st_filter = status.strip().upper()
    if st_filter == AdvertisementStatus.EXPIRED.value:
        return stmt.where(
            or_(
                Advertisement.status == AdvertisementStatus.EXPIRED.value,
                and_(
                    Advertisement.status == AdvertisementStatus.APPROVED.value,
                    Advertisement.end_date.is_not(None),
                    Advertisement.end_date < now_dt,
                ),
            )
        )
    if st_filter in (AdvertisementStatus.PENDING_APPROVAL.value, "PENDING"):
        return stmt.where(
            Advertisement.status.in_(
                [AdvertisementStatus.PENDING_APPROVAL.value, "PENDING"]
            )
        )
    if st_filter == AdvertisementStatus.APPROVED.value:
        return stmt.where(
            Advertisement.status == AdvertisementStatus.APPROVED.value,
            or_(
                Advertisement.end_date.is_(None),
                Advertisement.end_date >= now_dt,
            ),
        )
    return stmt.where(Advertisement.status == st_filter)


def _build_pagination(page: int, page_size: int, total: int) -> dict[str, int]:
    return {
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": (total + page_size - 1) // page_size if total > 0 else 0,
    }


async def _paginate_advertisements(
    db: DBSession,
    stmt,
    *,
    page: int,
    page_size: int,
    order_clauses: list | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    total = (
        await db.execute(select(func.count()).select_from(stmt.subquery()))
    ).scalar_one()
    clauses = order_clauses or [Advertisement.created_at.desc()]
    result = await db.execute(
        stmt.order_by(*clauses).limit(page_size).offset((page - 1) * page_size)
    )
    items = list(result.scalars().all())
    serialized = [
        AdvertisementOut.model_validate(a).model_dump(mode="json") for a in items
    ]
    return serialized, _build_pagination(page, page_size, total)


@router.get("/summary", dependencies=[APPROVE])
async def get_advertisements_summary(
    db: DBSession,
    advertiser_type: str | None = Query(default=None),
):
    """Server-side summary counts for advertisements (Super Admin)."""
    now_dt = _now()
    stmt = select(Advertisement).where(Advertisement.is_deleted.is_(False))
    stmt = _apply_advertiser_type_filter(stmt, advertiser_type)

    rows = list((await db.execute(stmt)).scalars().all())
    summary = AdvertisementSummaryOut(total=len(rows))
    for ad in rows:
        st = (ad.status or "").upper()
        p_st = (ad.payment_status or "").upper()
        is_expired = ad.end_date is not None and ad.end_date < now_dt
        if p_st == "PAID":
            summary.total_revenue += float(ad.amount or 0)
        if st == AdvertisementStatus.EXPIRED.value or (
            st == AdvertisementStatus.APPROVED.value and is_expired
        ):
            summary.expired += 1
        elif st in (AdvertisementStatus.PENDING_APPROVAL.value, "PENDING"):
            summary.pending_approval += 1
        elif st == AdvertisementStatus.APPROVED.value and ad.is_active:
            summary.active += 1
        elif st == AdvertisementStatus.REJECTED.value:
            summary.rejected += 1
        elif st == AdvertisementStatus.DRAFT.value:
            summary.drafts += 1

    return ok("Advertisement summary fetched successfully", summary.model_dump())


@router.get("/pending", dependencies=[APPROVE])
async def list_pending_advertisements(
    db: DBSession,
    advertiser_type: str | None = Query(default=None),
    search: str | None = Query(default=None, max_length=200),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """List all advertisements awaiting Super Admin approval across every role."""
    stmt = select(Advertisement).where(
        Advertisement.is_deleted.is_(False),
        Advertisement.status.in_(
            [AdvertisementStatus.PENDING_APPROVAL.value, "PENDING"]
        ),
    )
    stmt = _apply_advertiser_type_filter(stmt, advertiser_type)

    rank_expr = None
    if search and search.strip():
        where_cond, rank_expr = AdvertisementRepository.build_search_expressions(
            search.strip()
        )
        if where_cond is not None:
            stmt = stmt.where(where_cond)

    order_clauses = (
        [rank_expr.asc(), Advertisement.created_at.desc()]
        if rank_expr is not None
        else [
            Advertisement.submitted_at.desc().nulls_last(),
            Advertisement.created_at.desc(),
        ]
    )
    items, pagination = await _paginate_advertisements(
        db,
        stmt,
        page=page,
        page_size=page_size,
        order_clauses=order_clauses,
    )
    return paginated("Pending advertisements fetched successfully", items, pagination)


@router.get("/my")
async def list_my_advertisements(
    current_user: CurrentUser,
    db: DBSession,
    status: str | None = Query(default=None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """Return the logged-in user's submitted, pending, approved, and rejected ads."""
    stmt = select(Advertisement).where(
        Advertisement.is_deleted.is_(False),
        Advertisement.advertiser_id == current_user.id,
    )
    stmt = _apply_status_filter(stmt, status, _now())
    items, pagination = await _paginate_advertisements(
        db, stmt, page=page, page_size=page_size
    )
    return paginated("My advertisements fetched successfully", items, pagination)


@router.delete("/my/{advertisement_id}", dependencies=[SUBMIT])
async def delete_my_draft_advertisement(
    advertisement_id: UUID,
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
):
    """Cancel and delete the logged-in user's own unpaid draft advertisement."""
    await AdvertisementService(db).cancel_or_delete_advertisement(
        advertisement_id,
        current_user=current_user,
        draft_only=True,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    return ok("Draft advertisement deleted successfully")


# ── Standalone Image Upload & Unified Booking Submission ───────────────


@router.post("/upload-image", status_code=201, dependencies=[SUBMIT])
@router.post("/upload", status_code=201, dependencies=[SUBMIT])
@router.post("/images/upload", status_code=201, dependencies=[SUBMIT])
async def upload_advertisement_image(
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
    file: UploadFile | None = File(default=None),
    cover_image: UploadFile | None = File(default=None),
    large_image: UploadFile | None = File(default=None),
    image_type: str = Form(default="cover"),
):
    """Upload a cover or large advertisement image and return its public URL."""
    service = AdvertisementService(db)
    ip = request.client.host if request.client else None
    ua = request.headers.get("user-agent")
    base_url = str(request.base_url)

    if cover_image is not None and large_image is not None:
        cover_res = await service.upload_standalone_image(
            user_id=current_user.id,
            image_type="cover",
            file_name=cover_image.filename,
            content=await cover_image.read(),
            mime_type=cover_image.content_type,
            group_id=current_user.group_id,
            ip_address=ip,
            user_agent=ua,
            base_url=base_url,
        )
        large_res = await service.upload_standalone_image(
            user_id=current_user.id,
            image_type="large",
            file_name=large_image.filename,
            content=await large_image.read(),
            mime_type=large_image.content_type,
            group_id=current_user.group_id,
            ip_address=ip,
            user_agent=ua,
            base_url=base_url,
        )
        await db.flush()
        return created(
            "Advertisement images uploaded successfully",
            {
                "url": cover_res.url,
                "thumb_url": cover_res.thumb_url,
                "cover_image_url": cover_res.url,
                "large_image_url": large_res.url,
                "image_type": "both",
                "media_id": str(cover_res.media_id),
            },
        )

    chosen_file = file or cover_image or large_image
    if chosen_file is None or not chosen_file.filename:
        raise BadRequestException("Image file is required.", "IMAGE_FILE_REQUIRED")

    effective_type = image_type
    if cover_image is not None and file is None:
        effective_type = "cover"
    elif large_image is not None and file is None:
        effective_type = "large"

    uploaded = await service.upload_standalone_image(
        user_id=current_user.id,
        image_type=effective_type,
        file_name=chosen_file.filename,
        content=await chosen_file.read(),
        mime_type=chosen_file.content_type,
        group_id=current_user.group_id,
        ip_address=ip,
        user_agent=ua,
        base_url=base_url,
    )
    await db.flush()
    return created(
        "Advertisement image uploaded successfully",
        uploaded.model_dump(mode="json"),
    )


async def _handle_booking_submission(
    *,
    request: Request,
    current_user: User,
    db: DBSession,
    force_test_submit: bool = False,
):
    content_type = (request.headers.get("content-type") or "").lower()
    cover_bytes: bytes | None = None
    cover_name: str | None = None
    cover_mime: str | None = None
    large_bytes: bytes | None = None
    large_name: str | None = None
    large_mime: str | None = None

    if "multipart/form-data" in content_type:
        form = await request.form()
        data: dict[str, Any] = {}
        for key, value in form.multi_items():
            if hasattr(value, "read") and hasattr(value, "filename"):
                if key == "cover_image" and value.filename:
                    cover_bytes = await value.read()
                    cover_name = value.filename
                    cover_mime = value.content_type
                elif key == "large_image" and value.filename:
                    large_bytes = await value.read()
                    large_name = value.filename
                    large_mime = value.content_type
            else:
                data[key] = value
    else:
        try:
            raw_body = await request.json()
            if not isinstance(raw_body, dict):
                raise BadRequestException("Request body must be a JSON object.")
            data = raw_body
        except BadRequestException:
            raise
        except Exception as exc:
            raise BadRequestException("Invalid JSON request body.") from exc

    body = AdvertisementBookRequest(
        title=str(data.get("title") or ""),
        person_name=data.get("person_name") or None,
        mobile_number=data.get("mobile_number") or None,
        group_id=_parse_optional_uuid(data.get("group_id"), "group_id"),
        start_date=data.get("start_date") or None,
        end_date=data.get("end_date") or None,
        plan_id=_parse_optional_uuid(data.get("plan_id"), "plan_id"),
        subscription_plan_id=_parse_optional_uuid(
            data.get("subscription_plan_id"), "subscription_plan_id"
        ),
        guest_plan_id=_parse_optional_uuid(data.get("guest_plan_id"), "guest_plan_id"),
        subscription_months=_parse_optional_int(
            data.get("subscription_months"), "subscription_months"
        ),
        amount=_parse_optional_decimal(data.get("amount"), "amount"),
        cover_image_url=data.get("cover_image_url") or None,
        cover_image_thumb_url=data.get("cover_image_thumb_url") or None,
        large_image_url=data.get("large_image_url") or None,
        description=data.get("description") or None,
        placement=str(data.get("placement") or "HOME_BANNER"),
        target_url=data.get("target_url") or None,
        test_submit=_parse_optional_bool(data.get("test_submit"))
        if "test_submit" in data
        else None,
    )

    ad, order_payload, payment_mode = await AdvertisementService(
        db
    ).submit_advertisement_booking(
        current_user=current_user,
        title=body.title,
        person_name=body.person_name,
        mobile_number=body.mobile_number,
        group_id=body.group_id,
        start_date=body.start_date,
        end_date=body.end_date,
        plan_id=body.plan_id,
        subscription_plan_id=body.subscription_plan_id,
        guest_plan_id=body.guest_plan_id,
        subscription_months=body.subscription_months,
        requested_amount=body.amount,
        cover_image_url=body.cover_image_url,
        cover_image_thumb_url=body.cover_image_thumb_url,
        large_image_url=body.large_image_url,
        cover_file_name=cover_name,
        cover_content=cover_bytes,
        cover_mime_type=cover_mime,
        large_file_name=large_name,
        large_content=large_bytes,
        large_mime_type=large_mime,
        description=body.description,
        target_url=body.target_url,
        placement=body.placement,
        require_large_image=False,
        force_test_submit=force_test_submit or bool(body.test_submit),
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        base_url=str(request.base_url),
    )

    is_test_bypass = payment_mode == "TEST_BYPASS"
    resp = AdvertisementSubmitResponse(
        advertisement=AdvertisementOut.model_validate(ad),
        payment_mode=payment_mode,
        payment_required=not is_test_bypass,
        payment_status=ad.payment_status or ("TEST_BYPASS" if is_test_bypass else "PENDING"),
        payment=order_payload,
        show_approval_popup=is_test_bypass,
        popup_title="Submitted for Approval" if is_test_bypass else None,
        popup_message=(
            "Payment successful / Sent to Super Admin for approval, will go live soon."
            if is_test_bypass
            else None
        ),
    )
    msg = (
        "Advertisement submitted for Super Admin approval"
        if is_test_bypass
        else "Advertisement created and Razorpay order initiated"
    )
    return created(msg, resp.model_dump(mode="json"))


@router.post("/submit", status_code=201, dependencies=[SUBMIT])
@router.post("/book", status_code=201, dependencies=[SUBMIT])
async def submit_advertisement_booking(
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
):
    """Submit an advertisement from the 3-step Flutter booking flow (JSON or multipart).

    - When server ``payment_mode`` is ``TEST_BYPASS``, creates the ad directly with
      ``status = PENDING_APPROVAL`` and ``is_active = false`` (no Razorpay charge).
    - When server ``payment_mode`` is ``RAZORPAY``, creates ``status = DRAFT`` and
      initiates a Razorpay order to be verified via ``/{id}/payment/verify``.
    """
    return await _handle_booking_submission(
        request=request, current_user=current_user, db=db, force_test_submit=False
    )


@router.post("/test-submit", status_code=201, dependencies=[SUBMIT])
async def test_submit_advertisement(
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
):
    """Test-mode booking endpoint (requires server payment_mode == TEST_BYPASS)."""
    return await _handle_booking_submission(
        request=request, current_user=current_user, db=db, force_test_submit=True
    )


# ── Main List, Create, Form Create ─────────────────────────────────────


@router.get("")
async def list_advertisements(
    db: DBSession,
    current_user: OptionalUser = None,
    group_id: UUID | None = Query(default=None),
    status: str | None = Query(default=None),
    placement: str | None = Query(default=None),
    advertiser_type: str | None = Query(default=None),
    payment_status: str | None = Query(default=None),
    active_only: bool = Query(default=False),
    include_all: bool = Query(default=False),
    search: str | None = Query(default=None, max_length=200),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """List advertisements.

    - For Flutter carousel / non-admin callers (and default calls without ``include_all``
      or ``status``): returns ONLY approved, active ads within ``start_date``–``end_date``.
    - For Admin Panel (Super Admin / Group Admin with ``include_all=true`` or explicit
      ``status``): supports filtering across statuses and advertiser roles.
    """
    caller_role = _user_role_name(current_user)
    is_admin = caller_role in (RoleName.SUPER_ADMIN, RoleName.GROUP_ADMIN)
    now_dt = _now()

    stmt = select(Advertisement).where(Advertisement.is_deleted.is_(False))
    rank_expr = None
    if search and search.strip():
        where_cond, rank_expr = AdvertisementRepository.build_search_expressions(
            search.strip()
        )
        if where_cond is not None:
            stmt = stmt.where(where_cond)

    if group_id is not None:
        stmt = stmt.where(
            or_(
                Advertisement.group_id == group_id,
                Advertisement.group_id.is_(None),
            )
        )

    stmt = _apply_advertiser_type_filter(stmt, advertiser_type)

    if payment_status is not None and payment_status.strip() and payment_status.strip().upper() != "ALL":
        stmt = stmt.where(
            Advertisement.payment_status == payment_status.strip().upper()
        )

    if placement is not None and placement.strip():
        stmt = stmt.where(Advertisement.placement == placement.strip())

    # Enforce live-only visibility unless an admin explicitly requested management view
    enforce_live_feed = (
        not is_admin
        or active_only
        or (not include_all and not (status and status.strip()))
    )

    if enforce_live_feed:
        stmt = stmt.where(
            Advertisement.is_active.is_(True),
            Advertisement.status == AdvertisementStatus.APPROVED.value,
            or_(
                Advertisement.start_date.is_(None),
                Advertisement.start_date <= now_dt,
            ),
            or_(
                Advertisement.end_date.is_(None),
                Advertisement.end_date >= now_dt,
            ),
        )
    else:
        # Admin management list
        if caller_role is RoleName.GROUP_ADMIN and current_user is not None:
            admin_group_id = await get_admin_scope(db, current_user)
            stmt = stmt.where(
                or_(
                    and_(
                        Advertisement.is_active.is_(True),
                        Advertisement.status == AdvertisementStatus.APPROVED.value,
                    ),
                    Advertisement.group_id == admin_group_id,
                    Advertisement.advertiser_id == current_user.id,
                )
            )

        stmt = _apply_status_filter(stmt, status, now_dt)

    order_clauses = (
        [rank_expr.asc(), Advertisement.created_at.desc()]
        if rank_expr is not None
        else [Advertisement.created_at.desc()]
    )
    items, pagination = await _paginate_advertisements(
        db,
        stmt,
        page=page,
        page_size=page_size,
        order_clauses=order_clauses,
    )
    return paginated("Advertisements fetched successfully", items, pagination)


@router.post("", dependencies=[SUBMIT])
async def create_advertisement(
    body: AdvertisementCreate,
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
):
    """Create a new advertisement.

    - Super Admin / Group Admin direct panel creation defaults to ``APPROVED`` & ``is_active=True``
      unless ``submit_for_approval``, ``test_submit``, or ``status="PENDING_APPROVAL"`` is passed.
    - Member / Guest calls are routed through the approval + payment-mode booking workflow
      and NEVER go live without Super Admin approval.
    """
    role = _user_role_name(current_user)
    is_admin = role in (RoleName.SUPER_ADMIN, RoleName.GROUP_ADMIN)
    wants_approval_flow = (
        not is_admin
        or bool(body.submit_for_approval)
        or bool(body.test_submit)
        or (body.status or "").upper() == AdvertisementStatus.PENDING_APPROVAL.value
    )

    if wants_approval_flow:
        ad, _, _ = await AdvertisementService(db).submit_advertisement_booking(
            current_user=current_user,
            title=body.title,
            person_name=body.person_name,
            mobile_number=body.mobile_number,
            group_id=body.group_id,
            start_date=body.start_date,
            end_date=body.end_date,
            plan_id=body.plan_id,
            subscription_plan_id=body.subscription_plan_id,
            guest_plan_id=body.guest_plan_id,
            subscription_months=body.subscription_months,
            requested_amount=body.amount,
            cover_image_url=body.cover_image_url,
            cover_image_thumb_url=body.cover_image_thumb_url,
            large_image_url=body.large_image_url,
            description=body.description,
            target_url=body.target_url,
            placement=body.placement,
            require_large_image=False,
            force_test_submit=bool(body.test_submit),
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
            base_url=str(request.base_url),
        )
        return created(
            "Advertisement submitted for Super Admin approval",
            AdvertisementOut.model_validate(ad),
        )

    effective_group_id = await resolve_managed_group(db, current_user, body.group_id)

    start_dt = _to_utc_datetime(body.start_date) or _now()
    months = (
        body.subscription_months
        if body.subscription_months and body.subscription_months > 0
        else 1
    )
    plan, expiry_dt = await _resolve_subscription(
        db,
        months=months,
        start_dt=start_dt,
        requested_amount=body.amount,
        user_role=role.value if role else "ALL",
        plan_id=body.plan_id or body.subscription_plan_id,
    )
    ad_end_dt = _to_utc_datetime(body.end_date)

    person_name = body.person_name or current_user.full_name or "Advertiser"
    mobile_number = body.mobile_number or current_user.phone_number or ""

    media_url = body.media_url or body.cover_image_url or body.large_image_url

    initial_status = body.status or AdvertisementStatus.APPROVED.value
    initial_payment_status = body.payment_status or "WAIVED"

    ad = await AdvertisementRepository(db).create(
        advertiser_id=current_user.id,
        advertiser_type="GROUP",
        group_id=effective_group_id,
        title=body.title,
        person_name=person_name,
        mobile_number=mobile_number,
        description=body.description,
        media_url=media_url,
        media_type=body.media_type,
        cover_image_url=body.cover_image_url,
        cover_image_thumb_url=body.cover_image_thumb_url or body.cover_image_url,
        large_image_url=body.large_image_url,
        amount=plan.price,
        subscription_months=plan.months,
        subscription_plan_id=plan.id,
        guest_plan_label=plan.label,
        currency=plan.currency,
        purchased_at=_now(),
        subscription_start_date=start_dt,
        subscription_expiry_date=expiry_dt,
        placement=body.placement,
        start_date=start_dt,
        end_date=ad_end_dt,
        target_url=body.target_url,
        status=initial_status,
        is_active=body.is_active if body.is_active is not None else True,
        payment_status=initial_payment_status,
        payment_mode="MANUAL",
        payment_id=body.payment_id,
    )
    await db.flush()

    await AuditService(db).log(
        AuditAction.ADVERTISEMENT_CREATE,
        user_id=current_user.id,
        entity_type="advertisement",
        entity_id=ad.id,
        details={
            "title": ad.title,
            "group_id": str(ad.group_id) if ad.group_id else None,
        },
    )
    await db.flush()
    await db.refresh(ad)
    return created(
        "Advertisement created successfully", AdvertisementOut.model_validate(ad)
    )


@router.post("/form", dependencies=[SUBMIT])
async def create_advertisement_form(
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
    title: str = Form(...),
    person_name: str | None = Form(default=None),
    mobile_number: str | None = Form(default=None),
    group_id: str | None = Form(default=None),
    start_date: str | None = Form(default=None),
    end_date: str | None = Form(default=None),
    plan_id: str | None = Form(default=None),
    subscription_months: int = Form(default=1),
    amount: str | None = Form(default=None),
    description: str | None = Form(default=None),
    target_url: str | None = Form(default=None),
    placement: str = Form(default="HOME_BANNER"),
    submit_for_approval: bool = Form(default=False),
    test_submit: bool = Form(default=False),
    cover_image: UploadFile | None = File(default=None),
    large_image: UploadFile | None = File(default=None),
):
    """Create an advertisement via multipart form, with optional images."""
    parsed_group_id = _parse_optional_uuid(group_id, "group_id")
    parsed_plan_id = _parse_optional_uuid(plan_id, "plan_id")
    parsed_amount = _parse_optional_decimal(amount, "amount")

    role = _user_role_name(current_user)
    is_admin = role in (RoleName.SUPER_ADMIN, RoleName.GROUP_ADMIN)
    if not is_admin or submit_for_approval or test_submit:
        cover_bytes = (
            await cover_image.read() if cover_image and cover_image.filename else None
        )
        large_bytes = (
            await large_image.read() if large_image and large_image.filename else None
        )
        ad, _, _ = await AdvertisementService(db).submit_advertisement_booking(
            current_user=current_user,
            title=title,
            person_name=person_name,
            mobile_number=mobile_number,
            group_id=parsed_group_id,
            start_date=start_date,
            end_date=end_date,
            plan_id=parsed_plan_id,
            subscription_months=subscription_months,
            requested_amount=parsed_amount,
            cover_file_name=cover_image.filename if cover_image else None,
            cover_content=cover_bytes,
            cover_mime_type=cover_image.content_type if cover_image else None,
            large_file_name=large_image.filename if large_image else None,
            large_content=large_bytes,
            large_mime_type=large_image.content_type if large_image else None,
            description=description,
            target_url=target_url,
            placement=placement,
            require_large_image=False,
            force_test_submit=test_submit,
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
            base_url=str(request.base_url),
        )
        return created(
            "Advertisement submitted for Super Admin approval",
            AdvertisementOut.model_validate(ad),
        )

    effective_group_id = await resolve_managed_group(
        db, current_user, parsed_group_id
    )

    parsed_start: datetime | None = None
    if start_date:
        try:
            parsed_start = datetime.fromisoformat(start_date)
        except ValueError:
            parsed_start = _now()
    start_dt = _to_utc_datetime(parsed_start) or _now()

    months = subscription_months if subscription_months > 0 else 1
    plan, expiry_dt = await _resolve_subscription(
        db,
        months=months,
        start_dt=start_dt,
        requested_amount=parsed_amount,
        user_role=role.value if role else "ALL",
        plan_id=parsed_plan_id,
    )
    ad_end_dt = _to_utc_datetime(end_date) if end_date else None

    p_name = person_name or current_user.full_name or "Advertiser"
    m_number = mobile_number or current_user.phone_number or ""

    ad = await AdvertisementRepository(db).create(
        advertiser_id=current_user.id,
        advertiser_type="GROUP",
        group_id=effective_group_id,
        title=title,
        person_name=p_name,
        mobile_number=m_number,
        description=description,
        placement=placement,
        start_date=start_dt,
        end_date=ad_end_dt,
        target_url=target_url,
        amount=plan.price,
        subscription_months=plan.months,
        subscription_plan_id=plan.id,
        guest_plan_label=plan.label,
        currency=plan.currency,
        purchased_at=_now(),
        subscription_start_date=start_dt,
        subscription_expiry_date=expiry_dt,
        status=AdvertisementStatus.APPROVED.value,
        is_active=True,
        payment_status="WAIVED",
        payment_mode="MANUAL",
    )
    await db.flush()

    ad_service = AdvertisementService(db)
    ip = request.client.host if request.client else None
    ua = request.headers.get("user-agent")
    base_url = str(request.base_url)

    if cover_image and cover_image.filename:
        cover_bytes = await cover_image.read()
        if cover_bytes:
            await ad_service.upload_cover(
                ad,
                file_name=cover_image.filename,
                content=cover_bytes,
                mime_type=cover_image.content_type,
                uploaded_by=current_user.id,
                ip_address=ip,
                user_agent=ua,
                base_url=base_url,
            )

    if large_image and large_image.filename:
        large_bytes = await large_image.read()
        if large_bytes:
            await ad_service.upload_large(
                ad,
                file_name=large_image.filename,
                content=large_bytes,
                mime_type=large_image.content_type,
                uploaded_by=current_user.id,
                ip_address=ip,
                user_agent=ua,
                base_url=base_url,
            )

    await AuditService(db).log(
        AuditAction.ADVERTISEMENT_CREATE,
        user_id=current_user.id,
        entity_type="advertisement",
        entity_id=ad.id,
        details={
            "title": ad.title,
            "group_id": str(ad.group_id) if ad.group_id else None,
        },
    )
    await db.flush()
    await db.refresh(ad)
    return created(
        "Advertisement created successfully", AdvertisementOut.model_validate(ad)
    )


# ── Guest Advertisement Plans & Payment Workflow ───────────────────────


@router.get("/guest/plans")
async def list_guest_advertisement_plans(
    db: DBSession,
    current_user: CurrentUser,
    include_inactive: bool = Query(default=False),
):
    """List Guest Advertisement plans (separate pricing & durations from Group Ads)."""
    role = resolve_role_name(current_user.role.name) if current_user.role else None
    active_only = True
    if include_inactive:
        if role is not RoleName.SUPER_ADMIN:
            raise ForbiddenException("Only Super Admin can view inactive guest plans.")
        active_only = False

    plans = await AdvertisementService(db).list_guest_plans(active_only=active_only)
    return ok(
        "Guest advertisement plans fetched successfully",
        [GuestAdPlanOut.model_validate(p).model_dump(mode="json") for p in plans],
    )


@router.post("/guest/plans", status_code=201, dependencies=[PRICING_MANAGE])
async def create_guest_advertisement_plan(
    body: GuestAdPlanCreate,
    current_user: CurrentUser,
    db: DBSession,
):
    """Create a custom Guest Advertisement plan & pricing (Super Admin only)."""
    plan = await AdvertisementService(db).create_guest_plan(
        body, user_id=current_user.id
    )
    return created(
        "Guest advertisement plan created successfully",
        GuestAdPlanOut.model_validate(plan).model_dump(mode="json"),
    )


@router.put("/guest/plans/{plan_id}", dependencies=[PRICING_MANAGE])
async def update_guest_advertisement_plan(
    plan_id: UUID,
    body: GuestAdPlanUpdate,
    current_user: CurrentUser,
    db: DBSession,
):
    """Update a Guest Advertisement plan's price, duration, or status (Super Admin only)."""
    plan = await AdvertisementService(db).update_guest_plan(
        plan_id, body, user_id=current_user.id
    )
    return ok(
        "Guest advertisement plan updated successfully",
        GuestAdPlanOut.model_validate(plan).model_dump(mode="json"),
    )


@router.delete("/guest/plans/{plan_id}", dependencies=[PRICING_MANAGE])
async def delete_guest_advertisement_plan(
    plan_id: UUID,
    current_user: CurrentUser,
    db: DBSession,
):
    """Delete an unused Guest Advertisement plan, or deactivate if already used."""
    result = await AdvertisementService(db).delete_guest_plan(
        plan_id, user_id=current_user.id
    )
    msg = (
        "Guest plan deactivated because advertisements reference it"
        if result["deactivated"]
        else "Guest advertisement plan deleted successfully"
    )
    return ok(msg, result)


@router.post("/guest/submit", status_code=201, dependencies=[GUEST_SUBMIT])
async def submit_guest_advertisement(
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
    person_name: str = Form(...),
    mobile_number: str = Form(...),
    title: str = Form(...),
    start_date: str = Form(...),
    guest_plan_id: str | None = Form(default=None),
    description: str | None = Form(default=None),
    target_url: str | None = Form(default=None),
    placement: str = Form(default="HOME_BANNER"),
    test_submit: bool = Form(default=False),
    cover_image: UploadFile = File(...),
    large_image: UploadFile = File(...),
):
    """Submit a Guest Advertisement with Cover + Large image."""
    cover_bytes = await cover_image.read()
    large_bytes = await large_image.read()
    parsed_plan_id = _parse_optional_uuid(guest_plan_id, "guest_plan_id")

    ad, order_payload, payment_mode = await AdvertisementService(
        db
    ).submit_guest_advertisement(
        current_user=current_user,
        person_name=person_name,
        mobile_number=mobile_number,
        title=title,
        start_date=start_date,
        guest_plan_id=parsed_plan_id,
        cover_file_name=cover_image.filename,
        cover_content=cover_bytes,
        cover_mime_type=cover_image.content_type,
        large_file_name=large_image.filename,
        large_content=large_bytes,
        large_mime_type=large_image.content_type,
        description=description,
        target_url=target_url,
        placement=placement,
        force_test_submit=test_submit,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        base_url=str(request.base_url),
    )
    is_test_bypass = payment_mode == "TEST_BYPASS"
    payload = GuestAdSubmitOut(
        advertisement=AdvertisementOut.model_validate(ad),
        payment=order_payload,
        payment_mode=payment_mode,
        payment_required=not is_test_bypass,
        payment_status=ad.payment_status or ("TEST_BYPASS" if is_test_bypass else "PENDING"),
        show_approval_popup=is_test_bypass,
        popup_title="Submitted for Approval" if is_test_bypass else None,
        popup_message=(
            "Payment successful / Sent to Super Admin for approval, will go live soon."
            if is_test_bypass
            else None
        ),
    )
    return created(
        "Guest advertisement submitted for Super Admin approval"
        if is_test_bypass
        else "Guest advertisement created and Razorpay order initiated",
        payload.model_dump(mode="json"),
    )


@router.get("/guest/my-ads", dependencies=[GUEST_SUBMIT])
async def list_my_guest_advertisements(
    current_user: CurrentUser,
    db: DBSession,
    status: str | None = Query(default=None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """List advertisements submitted by the logged-in Guest user."""
    stmt = select(Advertisement).where(
        Advertisement.is_deleted.is_(False),
        Advertisement.advertiser_type == "GUEST",
        Advertisement.advertiser_id == current_user.id,
    )
    stmt = _apply_status_filter(stmt, status, _now())
    items, pagination = await _paginate_advertisements(
        db, stmt, page=page, page_size=page_size
    )
    return paginated("My guest advertisements fetched successfully", items, pagination)


@router.get("/guest/payments", dependencies=[APPROVE])
async def list_guest_advertisement_payments(
    current_user: CurrentUser,
    db: DBSession,
    status: str | None = Query(default=None),
    payment_status: str | None = Query(default=None),
    search: str | None = Query(default=None, max_length=200),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """Super Admin list of Guest Advertisements, payments, and summary metrics."""
    _ = current_user
    now_dt = _now()

    all_guest_res = await db.execute(
        select(Advertisement).where(
            Advertisement.is_deleted.is_(False),
            Advertisement.advertiser_type == "GUEST",
        )
    )
    all_guest_ads = list(all_guest_res.scalars().all())
    summary = GuestAdSummaryOut(total_guest_ads=len(all_guest_ads))
    for g in all_guest_ads:
        st = (g.status or "").upper()
        p_st = (g.payment_status or "").upper()
        is_expired = g.end_date is not None and g.end_date < now_dt
        if p_st == "PAID":
            summary.total_revenue += float(g.amount or 0)
        if st == AdvertisementStatus.EXPIRED.value or (
            st == AdvertisementStatus.APPROVED.value and is_expired
        ):
            summary.expired += 1
        elif st == AdvertisementStatus.PENDING_APPROVAL.value:
            summary.pending_approval += 1
        elif st == AdvertisementStatus.APPROVED.value and g.is_active:
            summary.approved_live += 1
        elif st == AdvertisementStatus.REJECTED.value:
            summary.rejected += 1
        elif st == AdvertisementStatus.DRAFT.value or p_st in ("PENDING", "FAILED"):
            summary.unpaid_drafts += 1

    stmt = select(Advertisement).where(
        Advertisement.is_deleted.is_(False),
        Advertisement.advertiser_type == "GUEST",
    )
    rank_expr = None
    if search and search.strip():
        where_cond, rank_expr = AdvertisementRepository.build_search_expressions(
            search.strip()
        )
        if where_cond is not None:
            stmt = stmt.where(where_cond)

    stmt = _apply_status_filter(stmt, status, now_dt)

    if (
        payment_status
        and payment_status.strip()
        and payment_status.strip().upper() != "ALL"
    ):
        stmt = stmt.where(
            Advertisement.payment_status == payment_status.strip().upper()
        )

    order_clauses = (
        [rank_expr.asc(), Advertisement.created_at.desc()]
        if rank_expr is not None
        else [Advertisement.created_at.desc()]
    )
    items, pagination = await _paginate_advertisements(
        db, stmt, page=page, page_size=page_size, order_clauses=order_clauses
    )
    return {
        "success": True,
        "message": "Guest advertisement payments fetched successfully",
        "data": items,
        "summary": summary.model_dump(mode="json"),
        "pagination": pagination,
    }


@router.post("/guest/manual", status_code=201, dependencies=[APPROVE])
async def create_manual_guest_advertisement(
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
    person_name: str = Form(...),
    mobile_number: str = Form(...),
    title: str = Form(...),
    start_date: str | None = Form(default=None),
    end_date: str | None = Form(default=None),
    guest_plan_id: str | None = Form(default=None),
    custom_amount: Decimal | None = Form(default=None),
    payment_method: str = Form(default="CASH"),
    transaction_id: str | None = Form(default=None),
    admin_notes: str | None = Form(default=None),
    auto_approve: bool = Form(default=True),
    description: str | None = Form(default=None),
    target_url: str | None = Form(default=None),
    placement: str = Form(default="HOME_BANNER"),
    cover_image: UploadFile | None = File(default=None),
    large_image: UploadFile | None = File(default=None),
):
    """Super Admin manual Guest Advertisement creation with optional custom amount."""
    cover_bytes = (
        await cover_image.read() if cover_image and cover_image.filename else None
    )
    large_bytes = (
        await large_image.read() if large_image and large_image.filename else None
    )
    parsed_plan_id = _parse_optional_uuid(guest_plan_id, "guest_plan_id")

    ad = await AdvertisementService(db).create_manual_guest_ad(
        current_user=current_user,
        person_name=person_name,
        mobile_number=mobile_number,
        title=title,
        start_date=start_date,
        end_date=end_date,
        guest_plan_id=parsed_plan_id,
        custom_amount=custom_amount,
        payment_method=payment_method,
        transaction_id=transaction_id,
        admin_notes=admin_notes,
        auto_approve=auto_approve,
        description=description,
        target_url=target_url,
        placement=placement,
        cover_file_name=cover_image.filename if cover_image else None,
        cover_content=cover_bytes,
        cover_mime_type=cover_image.content_type if cover_image else None,
        large_file_name=large_image.filename if large_image else None,
        large_content=large_bytes,
        large_mime_type=large_image.content_type if large_image else None,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        base_url=str(request.base_url),
    )
    return created(
        "Manual guest advertisement created successfully",
        AdvertisementOut.model_validate(ad).model_dump(mode="json"),
    )


@router.post("/guest/{advertisement_id}/payment/order", dependencies=[GUEST_SUBMIT])
async def create_guest_advertisement_payment_order(
    advertisement_id: UUID,
    current_user: CurrentUser,
    db: DBSession,
):
    """Create/retry a Razorpay order for an unpaid Guest Advertisement."""
    payload = await AdvertisementService(db).create_guest_ad_payment_order(
        advertisement_id, current_user=current_user
    )
    return ok(
        "Guest advertisement payment order created successfully",
        payload.model_dump(mode="json"),
    )


@router.post("/guest/{advertisement_id}/payment/verify", dependencies=[GUEST_SUBMIT])
async def verify_guest_advertisement_payment(
    advertisement_id: UUID,
    body: AdvertisementPaymentVerifyRequest,
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
):
    """Verify Razorpay payment signature and submit Guest Ad for Super Admin approval."""
    ad, receipt_url = await AdvertisementService(db).verify_guest_ad_payment(
        advertisement_id,
        razorpay_order_id=body.razorpay_order_id,
        razorpay_payment_id=body.razorpay_payment_id,
        razorpay_signature=body.razorpay_signature,
        current_user=current_user,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    resp = GuestAdPaymentVerifyOut(
        advertisement=AdvertisementOut.model_validate(ad),
        payment_status=ad.payment_status or "PAID",
        transaction_id=ad.transaction_id or body.razorpay_payment_id,
        receipt_url=receipt_url,
        show_approval_popup=True,
        popup_title="Payment Successful",
        popup_message=(
            "Your payment has been received. After Super Admin verification and "
            "approval, your advertisement will go live."
        ),
    )
    return ok(resp.popup_message, resp.model_dump(mode="json"))


# ── Single Advertisement & Item Operations ─────────────────────────────


@router.get("/{advertisement_id}")
async def get_advertisement(advertisement_id: UUID, db: DBSession):
    ad = await AdvertisementRepository(db).get_by_id(advertisement_id)
    if ad is None or ad.is_deleted:
        raise NotFoundException("Advertisement", str(advertisement_id))
    return ok("Advertisement fetched successfully", AdvertisementOut.model_validate(ad))


@router.post("/{advertisement_id}/cover-image", dependencies=[SUBMIT])
async def upload_advertisement_cover_image(
    advertisement_id: UUID,
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
    file: UploadFile = File(...),
):
    """Upload or replace advertisement cover image (Recommended: 1200x628, Max: 2MB)."""
    repo = AdvertisementRepository(db)
    ad = await repo.get_by_id(advertisement_id)
    if ad is None or ad.is_deleted:
        raise NotFoundException("Advertisement", str(advertisement_id))
    await _assert_ad_image_access(db, current_user, ad)

    content = await file.read()
    service = AdvertisementService(db)
    url = await service.upload_cover(
        ad,
        file_name=file.filename,
        content=content,
        mime_type=file.content_type,
        uploaded_by=current_user.id,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        base_url=str(request.base_url),
    )
    await AuditService(db).log(
        AuditAction.ADVERTISEMENT_IMAGE_UPLOAD,
        user_id=current_user.id,
        entity_type="advertisement",
        entity_id=ad.id,
        details={"field": "cover_image", "url": url},
    )
    await db.flush()
    await db.refresh(ad)
    return created(
        "Cover image uploaded successfully", AdvertisementOut.model_validate(ad)
    )


@router.delete("/{advertisement_id}/cover-image", dependencies=[SUBMIT])
async def delete_advertisement_cover_image(
    advertisement_id: UUID, current_user: CurrentUser, db: DBSession
):
    """Delete advertisement cover image."""
    repo = AdvertisementRepository(db)
    ad = await repo.get_by_id(advertisement_id)
    if ad is None or ad.is_deleted:
        raise NotFoundException("Advertisement", str(advertisement_id))
    await _assert_ad_image_access(db, current_user, ad)

    await AdvertisementService(db).remove_cover(ad)
    await db.flush()
    await db.refresh(ad)
    return ok("Cover image deleted successfully", AdvertisementOut.model_validate(ad))


@router.post("/{advertisement_id}/large-image", dependencies=[SUBMIT])
async def upload_advertisement_large_image(
    advertisement_id: UUID,
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
    file: UploadFile = File(...),
):
    """Upload or replace advertisement large image (Max: 5MB)."""
    repo = AdvertisementRepository(db)
    ad = await repo.get_by_id(advertisement_id)
    if ad is None or ad.is_deleted:
        raise NotFoundException("Advertisement", str(advertisement_id))
    await _assert_ad_image_access(db, current_user, ad)

    content = await file.read()
    service = AdvertisementService(db)
    url = await service.upload_large(
        ad,
        file_name=file.filename,
        content=content,
        mime_type=file.content_type,
        uploaded_by=current_user.id,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        base_url=str(request.base_url),
    )
    await AuditService(db).log(
        AuditAction.ADVERTISEMENT_IMAGE_UPLOAD,
        user_id=current_user.id,
        entity_type="advertisement",
        entity_id=ad.id,
        details={"field": "large_image", "url": url},
    )
    await db.flush()
    await db.refresh(ad)
    return created(
        "Large image uploaded successfully", AdvertisementOut.model_validate(ad)
    )


@router.delete("/{advertisement_id}/large-image", dependencies=[SUBMIT])
async def delete_advertisement_large_image(
    advertisement_id: UUID, current_user: CurrentUser, db: DBSession
):
    """Delete advertisement large image."""
    repo = AdvertisementRepository(db)
    ad = await repo.get_by_id(advertisement_id)
    if ad is None or ad.is_deleted:
        raise NotFoundException("Advertisement", str(advertisement_id))
    await _assert_ad_image_access(db, current_user, ad)

    await AdvertisementService(db).remove_large(ad)
    await db.flush()
    await db.refresh(ad)
    return ok("Large image deleted successfully", AdvertisementOut.model_validate(ad))


@router.post("/{advertisement_id}/approve", dependencies=[APPROVE])
async def approve_advertisement(
    advertisement_id: UUID,
    body: AdvertisementApproveRequest,
    current_user: CurrentUser,
    db: DBSession,
):
    repo = AdvertisementRepository(db)
    ad = await repo.get_by_id(advertisement_id)
    if ad is None or ad.is_deleted:
        raise NotFoundException("Advertisement", str(advertisement_id))

    is_guest_ad = (ad.advertiser_type or "").upper() == RoleName.GUEST.value
    pay_st = (ad.payment_status or "").upper()
    if body.approve:
        requires_settled = is_guest_ad or ad.status == AdvertisementStatus.DRAFT.value
        if requires_settled and pay_st not in ("PAID", "WAIVED", "TEST_BYPASS"):
            raise BadRequestException(
                "Advertisement payment must be completed before approval.",
                "PAYMENT_REQUIRED",
            )
        ad.status = AdvertisementStatus.APPROVED.value
        ad.is_active = True
        ad.approved_by = current_user.id
        ad.approved_at = _now()
        ad.rejection_reason = None
    else:
        ad.status = AdvertisementStatus.REJECTED.value
        ad.is_active = False
        ad.rejection_reason = body.rejection_reason or "Rejected by admin"

    await AuditService(db).log(
        AuditAction.ADVERTISEMENT_APPROVE,
        user_id=current_user.id,
        entity_type="advertisement",
        entity_id=ad.id,
        details={
            "approved": body.approve,
            "advertiser_type": ad.advertiser_type,
            "rejection_reason": ad.rejection_reason,
        },
    )
    await db.flush()
    await db.refresh(ad)

    return ok(
        "Advertisement status updated successfully", AdvertisementOut.model_validate(ad)
    )


@router.patch("/{advertisement_id}", dependencies=[CREATE])
async def update_advertisement(
    advertisement_id: UUID,
    body: AdvertisementUpdate,
    current_user: CurrentUser,
    db: DBSession,
):
    repo = AdvertisementRepository(db)
    ad = await repo.get_by_id(advertisement_id)
    if ad is None:
        raise NotFoundException("Advertisement", str(advertisement_id))
    await assert_group_access(db, current_user, ad.group_id)

    dump = body.model_dump(exclude_unset=True)
    if (
        (
            (ad.advertiser_type or "").upper() == RoleName.GUEST.value
            or ad.status == AdvertisementStatus.DRAFT.value
        )
        and dump.get("is_active") is True
        and (ad.payment_status or "").upper() not in ("PAID", "WAIVED", "TEST_BYPASS")
    ):
        raise BadRequestException(
            "Advertisement cannot be activated before payment is completed.",
            "PAYMENT_REQUIRED",
        )
    if "start_date" in dump:
        dump["start_date"] = _to_utc_datetime(dump["start_date"])
    if "end_date" in dump:
        dump["end_date"] = _to_utc_datetime(dump["end_date"])
    if "amount" in dump and dump["amount"] is not None:
        dump["amount"] = Decimal(str(dump["amount"])).quantize(Decimal("0.01"))
    if "subscription_months" in dump and dump["subscription_months"] is not None:
        dump["subscription_months"] = int(dump["subscription_months"])

    ad = await repo.update(ad, **dump)
    await AuditService(db).log(
        AuditAction.ADVERTISEMENT_UPDATE,
        user_id=current_user.id,
        entity_type="advertisement",
        entity_id=ad.id,
    )
    await db.flush()
    await db.refresh(ad)
    return ok("Advertisement updated successfully", AdvertisementOut.model_validate(ad))


@router.delete("/{advertisement_id}", dependencies=[SUBMIT])
async def delete_advertisement(
    advertisement_id: UUID,
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
):
    """Delete an ad (Admin) or cancel/delete the owner's own unpaid DRAFT + PENDING ad."""
    await AdvertisementService(db).cancel_or_delete_advertisement(
        advertisement_id,
        current_user=current_user,
        draft_only=False,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    return ok("Advertisement deleted successfully")


@router.post("/{advertisement_id}/cancel", dependencies=[SUBMIT])
async def cancel_draft_advertisement(
    advertisement_id: UUID,
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
):
    """Cancel and delete an unpaid DRAFT advertisement owned by the caller."""
    await AdvertisementService(db).cancel_or_delete_advertisement(
        advertisement_id,
        current_user=current_user,
        draft_only=True,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    return ok("Draft advertisement deleted successfully")


# ── Advertisement Renewal & Payment Endpoints ─────────────────────────


@router.post("/{advertisement_id}/renew", dependencies=[SUBMIT])
async def renew_advertisement(
    advertisement_id: UUID,
    body: AdvertisementRenewRequest,
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
):
    """Renew an expired advertisement for the owner (respects payment_mode & plan_id).

    - Only expired ads (``status == EXPIRED`` or ``status == APPROVED`` with ``end_date < now``)
      are eligible; ``REJECTED``, ``DRAFT``, ``PENDING_APPROVAL``, and active ads are rejected.
    - In ``TEST_BYPASS`` mode, applies the selected plan immediately and routes to
      ``PENDING_APPROVAL`` (when ``require_approval=true``) or ``APPROVED``.
    - In ``RAZORPAY`` mode, initiates a Razorpay order to be verified via
      ``POST /api/v1/advertisements/{advertisement_id}/payment/verify``.
    """
    ad, order_payload, payment_mode, require_approval = await AdvertisementService(
        db
    ).renew_advertisement(
        advertisement_id,
        current_user=current_user,
        plan_id=body.plan_id,
        subscription_plan_id=body.subscription_plan_id,
        guest_plan_id=body.guest_plan_id,
        subscription_months=body.subscription_months,
        requested_amount=body.amount,
        start_date=body.start_date,
        payment_method=body.payment_method,
        payment_status=body.payment_status,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )

    is_immediate = payment_mode in ("TEST_BYPASS", "MANUAL")
    is_test_bypass = payment_mode == "TEST_BYPASS"
    resp = AdvertisementSubmitResponse(
        advertisement=AdvertisementOut.model_validate(ad),
        payment_mode=payment_mode,
        payment_required=not is_immediate,
        payment_status=(
            (ad.payment_status or "PAID")
            if payment_mode == "MANUAL"
            else ("TEST_BYPASS" if is_test_bypass else "PENDING")
        ),
        payment=order_payload,
        show_approval_popup=is_test_bypass and require_approval,
        popup_title=(
            ("Submitted for Approval" if require_approval else "Advertisement Renewed")
            if is_immediate
            else None
        ),
        popup_message=(
            (
                "Payment successful / Sent to Super Admin for approval, will go live soon."
                if (is_test_bypass and require_approval)
                else "Your advertisement has been renewed and activated."
            )
            if is_immediate
            else None
        ),
    )
    msg = (
        (
            "Advertisement renewal submitted for Super Admin approval"
            if (is_test_bypass and require_approval)
            else "Advertisement renewed successfully"
        )
        if is_immediate
        else "Renewal Razorpay order initiated"
    )
    return ok(msg, resp.model_dump(mode="json"))


@router.post("/{advertisement_id}/payment/order", dependencies=[SUBMIT])
async def create_ad_payment_order(
    advertisement_id: UUID,
    current_user: CurrentUser,
    db: DBSession,
):
    """Create a Razorpay order for advertisement payment (all roles)."""
    repo = AdvertisementRepository(db)
    ad = await repo.get_by_id(advertisement_id)
    if ad is None or ad.is_deleted:
        raise NotFoundException("Advertisement", str(advertisement_id))

    amount = Decimal(str(ad.amount or 0))
    if amount <= Decimal("0"):
        await _assert_ad_image_access(db, current_user, ad)
        ad.payment_status = "WAIVED"
        await db.flush()
        return ok("Advertisement payment waived", {"status": "WAIVED"})

    payload = await AdvertisementService(db).create_ad_payment_order(
        advertisement_id, current_user=current_user, guest_only=False
    )
    return ok(
        "Payment order created successfully",
        AdvertisementPaymentOrderResponse(
            payment_id=payload.payment_id,
            order_id=payload.order_id,
            razorpay_order_id=payload.razorpay_order_id,
            razorpay_key_id=payload.razorpay_key_id,
            amount=payload.amount,
            amount_in_paise=payload.amount_in_paise,
            currency=payload.currency,
            advertisement_id=payload.advertisement_id,
            title=payload.title,
        ).model_dump(mode="json"),
    )


@router.post("/{advertisement_id}/payment/verify", dependencies=[SUBMIT])
async def verify_ad_payment(
    advertisement_id: UUID,
    body: AdvertisementPaymentVerifyRequest,
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
):
    """Verify Razorpay payment signature.

    - Submitted ads in DRAFT/PENDING_APPROVAL move to ``PENDING_APPROVAL`` (``is_active = false``)
      until Super Admin approves them.
    - Already-approved ads (e.g. Admin Panel payment collection/renewal) remain ``APPROVED``.
    """
    ad, receipt_url = await AdvertisementService(db).verify_ad_payment(
        advertisement_id,
        razorpay_order_id=body.razorpay_order_id,
        razorpay_payment_id=body.razorpay_payment_id,
        razorpay_signature=body.razorpay_signature,
        current_user=current_user,
        guest_only=False,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    is_pending = ad.status == AdvertisementStatus.PENDING_APPROVAL.value
    resp = GuestAdPaymentVerifyOut(
        advertisement=AdvertisementOut.model_validate(ad),
        payment_status=ad.payment_status or "PAID",
        transaction_id=ad.transaction_id or body.razorpay_payment_id,
        receipt_url=receipt_url,
        show_approval_popup=is_pending,
        popup_title="Payment Successful",
        popup_message=(
            "Your payment has been received. After Super Admin verification and "
            "approval, your advertisement will go live."
            if is_pending
            else "Payment verified and advertisement activated."
        ),
    )
    return ok(resp.popup_message, resp.model_dump(mode="json"))


@router.post("/{advertisement_id}/payment/link", dependencies=[CREATE])
async def create_ad_payment_link(
    advertisement_id: UUID,
    current_user: CurrentUser,
    db: DBSession,
    body: AdvertisementPaymentLinkRequest | None = None,
):
    """Generate a mobile-friendly Razorpay payment link for the advertiser."""
    from app.integrations.razorpay import create_razorpay_payment_link

    repo = AdvertisementRepository(db)
    ad = await repo.get_by_id(advertisement_id)
    if ad is None or ad.is_deleted:
        raise NotFoundException("Advertisement", str(advertisement_id))
    await assert_group_access(db, current_user, ad.group_id)

    months_val = (body.subscription_months if body and body.subscription_months else None) or (
        ad.subscription_months or 1
    )
    raw_amount = body.amount if body and body.amount is not None else ad.amount
    amount = Decimal(str(raw_amount or 0)).quantize(Decimal("0.01"))
    if amount <= Decimal("0"):
        raise BadRequestException("Cannot generate payment link for 0 amount")

    customer_phone = (ad.mobile_number or "").replace(" ", "").replace("-", "")
    customer_name = ad.person_name or "Advertiser"
    customer_info: dict[str, str] = {"name": customer_name}
    if len(customer_phone) >= 10:
        customer_info["contact"] = customer_phone

    link_data = create_razorpay_payment_link(
        amount=amount,
        description=f"JSSG Ad: {ad.title[:40]} ({months_val} mo)",
        customer=customer_info,
        notes={
            "workflow": (
                PaymentWorkflow.GUEST_ADVERTISEMENT.value
                if (ad.advertiser_type or "").upper() == "GUEST"
                else PaymentWorkflow.ADVERTISEMENT_SUBSCRIPTION.value
            ),
            "advertisement_id": str(ad.id),
            "title": ad.title[:50],
        },
    )

    return ok(
        "Payment link created successfully",
        {
            "payment_link_id": link_data.get("id"),
            "short_url": link_data.get("short_url"),
            "amount": float(amount),
            "currency": "INR",
        },
    )


@router.post("/{advertisement_id}/payment/manual", dependencies=[CREATE])
async def record_ad_manual_payment(
    advertisement_id: UUID,
    body: AdvertisementManualPaymentRequest,
    current_user: CurrentUser,
    db: DBSession,
):
    """Record manual/offline payment (Cash/UPI/Cheque/Bank Transfer) or Waive ad fee."""
    from app.models.payment import Payment

    repo = AdvertisementRepository(db)
    ad = await repo.get_by_id(advertisement_id)
    if ad is None or ad.is_deleted:
        raise NotFoundException("Advertisement", str(advertisement_id))

    is_guest_ad = (ad.advertiser_type or "").upper() == "GUEST"
    role = resolve_role_name(current_user.role.name) if current_user.role else None
    if is_guest_ad and role is not RoleName.SUPER_ADMIN:
        raise ForbiddenException(
            "Only Super Admin can manage guest advertisement payments."
        )
    if not is_guest_ad and role is not RoleName.SUPER_ADMIN:
        await assert_group_access(db, current_user, ad.group_id)

    method = (body.payment_method or "CASH").upper()
    now_dt = _now()

    if method == "WAIVED":
        ad.payment_status = "WAIVED"
        ad.payment_mode = "MANUAL"
        if body.amount is not None:
            ad.amount = Decimal(str(body.amount)).quantize(Decimal("0.01"))
        if body.auto_approve and role is RoleName.SUPER_ADMIN:
            ad.status = AdvertisementStatus.APPROVED.value
            ad.is_active = True
            ad.approved_by = current_user.id
            ad.approved_at = now_dt
        elif ad.status == AdvertisementStatus.DRAFT.value:
            ad.status = AdvertisementStatus.PENDING_APPROVAL.value
            ad.is_active = False
        ad.submitted_at = ad.submitted_at or now_dt
        await db.flush()
        await db.refresh(ad)
        return ok("Advertisement payment waived", AdvertisementOut.model_validate(ad))

    if body.amount is not None and (ad.payment_status or "").upper() != "PAID":
        ad.amount = Decimal(str(body.amount)).quantize(Decimal("0.01"))

    amount = Decimal(str(ad.amount or 0))
    txn_ref = (
        body.transaction_id
        or f"OFF-{now_dt.strftime('%Y%m%d')}-{str(ad.id)[:6].upper()}"
    )
    workflow_val = (
        PaymentWorkflow.GUEST_ADVERTISEMENT.value
        if is_guest_ad
        else PaymentWorkflow.ADVERTISEMENT_SUBSCRIPTION.value
    )

    meta = {
        "payment_method": method,
        "notes": body.notes,
        "advertisement_id": str(ad.id),
        "person_name": ad.person_name,
        "mobile_number": ad.mobile_number,
        "title": ad.title,
        "recorded_by": str(current_user.id),
        "workflow": workflow_val,
    }

    payment = Payment(
        member_id=None,
        group_id=ad.group_id,
        obligation_id=None,
        fee_id=None,
        order_id=f"ad_man_{str(uuid.uuid4())[:8]}",
        amount=amount,
        currency="INR",
        status="SUCCESS",
        provider="OFFLINE" if method in ("CASH", "CHEQUE") else "BANK_DIRECT",
        provider_reference=txn_ref,
        paid_at=now_dt,
        provider_metadata=json.dumps(meta),
        workflow=workflow_val,
        created_by=current_user.id,
    )
    db.add(payment)
    await db.flush()

    receipt_no = txn_ref
    try:
        from app.services.receipt_service import ReceiptService

        purpose_prefix = "Guest Advertisement" if is_guest_ad else "Advertisement"
        receipt = await ReceiptService(db).get_or_create_receipt(
            payment,
            donor_name=ad.person_name,
            donor_phone=ad.mobile_number,
            purpose=f"{purpose_prefix}: {ad.title}",
        )
        if receipt and receipt.receipt_number:
            receipt_no = receipt.receipt_number
    except Exception as exc:
        logger.warning("Failed to generate manual ad receipt: %s", exc)

    ad.payment_id = payment.id
    ad.payment_status = "PAID"
    ad.payment_mode = "MANUAL"
    ad.purchased_at = ad.purchased_at or now_dt
    ad.submitted_at = ad.submitted_at or now_dt
    if body.auto_approve and role is RoleName.SUPER_ADMIN:
        ad.status = AdvertisementStatus.APPROVED.value
        ad.is_active = True
        ad.approved_by = current_user.id
        ad.approved_at = now_dt
    elif ad.status == AdvertisementStatus.DRAFT.value:
        ad.status = AdvertisementStatus.PENDING_APPROVAL.value
        ad.is_active = False

    try:
        from app.services.notification_service import create_payment_notification

        await create_payment_notification(
            db,
            category="ad_payment",
            amount=Decimal(str(ad.amount or 0)),
            group_id=getattr(ad, "group_id", None),
            donor_name=ad.person_name if is_guest_ad else None,
            purpose=f"Guest Ad: {ad.title}" if is_guest_ad else ad.title,
            receipt_no=receipt_no,
            transaction_id=txn_ref,
            order_id=str(payment.id),
            recipient_id=ad.advertiser_id
            if is_guest_ad
            else (current_user.id if current_user else None),
            payment_id=ad.id,
            link="/admin/advertisements?tab=guest"
            if is_guest_ad
            else "/admin/advertisements",
        )
    except Exception as exc:
        logger.warning("Failed to create ad payment notification: %s", exc)

    await db.flush()
    await db.refresh(ad)

    return ok(
        "Manual payment recorded successfully", AdvertisementOut.model_validate(ad)
    )
