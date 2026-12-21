from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Query
from sqlalchemy import select

from app.core.exceptions import NotFoundException
from app.core.responses import ok, paginated
from app.dependencies import CurrentUser, DBSession, OptionalUser
from app.models.notification import Notification
from app.repositories.notification_repository import NotificationRepository
from app.schemas.notification import NotificationOut
from app.services.notification_service import get_group_admin_group_ids

router = APIRouter(prefix="/notifications", tags=["Notifications"])


def _now() -> datetime:
    return datetime.now(UTC)


async def _get_accessible_notification_or_404(
    db: DBSession, notification_id: UUID, current_user: CurrentUser
) -> Notification:
    repo = NotificationRepository(db)
    notification = await repo.get_by_id(notification_id)
    if notification is None:
        raise NotFoundException("Notification", str(notification_id))

    group_ids = await get_group_admin_group_ids(db, current_user)
    if not repo.can_user_access(notification, current_user, group_ids=group_ids):
        raise NotFoundException("Notification", str(notification_id))
    return notification


@router.get("")
async def list_notifications(
    db: DBSession,
    current_user: OptionalUser = None,
    category: str | None = Query(
        default=None,
        description="Filter by category: contribution, group_payment, ad_payment, payment, or all",
    ),
    unread_only: bool = Query(default=False),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    if current_user is None:
        return paginated(
            "Notifications fetched successfully",
            [],
            {
                "page": page,
                "page_size": page_size,
                "total": 0,
                "total_pages": 0,
            },
        )

    repo = NotificationRepository(db)
    user_id = current_user.id
    group_ids = await get_group_admin_group_ids(db, current_user)

    if unread_only:
        items = await repo.list_for_user(
            user_id,
            limit=page_size,
            offset=(page - 1) * page_size,
            category=category,
            current_user=current_user,
            group_ids=group_ids,
            unread_only=True,
        )
        unseen = await repo.count_unread(
            user_id,
            category=category,
            current_user=current_user,
            group_ids=group_ids,
        )
        return ok(
            "Unread notifications fetched successfully",
            {
                "unread_count": unseen,
                "items": [NotificationOut.model_validate(n) for n in items],
            },
        )

    items = await repo.list_for_user(
        user_id,
        limit=page_size,
        offset=(page - 1) * page_size,
        category=category,
        current_user=current_user,
        group_ids=group_ids,
    )
    total = await repo.count_for_user(
        user_id,
        category=category,
        current_user=current_user,
        group_ids=group_ids,
    )
    total_pages = (total + page_size - 1) // page_size if total > 0 else 0
    return paginated(
        "Notifications fetched successfully",
        [NotificationOut.model_validate(n) for n in items],
        {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        },
    )


@router.post("/read-all")
async def mark_all_read(current_user: CurrentUser, db: DBSession):
    repo = NotificationRepository(db)
    group_ids = await get_group_admin_group_ids(db, current_user)
    filters = repo._apply_filters(
        current_user=current_user,
        group_ids=group_ids,
    )
    result = await db.execute(
        select(Notification).where(
            *filters,
            Notification.is_read.is_(False),
        )
    )
    updated = 0
    now = _now()
    for notification in result.scalars().all():
        notification.is_read = True
        notification.read_at = now
        updated += 1
    await db.flush()
    return ok(f"Marked {updated} notifications as read", {"updated_count": updated})


@router.delete("")
@router.post("/clear")
async def clear_notifications(
    current_user: CurrentUser,
    db: DBSession,
    category: str | None = Query(
        default=None,
        description="Optional category to clear: contribution, group_payment, ad_payment, payment, or all",
    ),
):
    repo = NotificationRepository(db)
    group_ids = await get_group_admin_group_ids(db, current_user)
    deleted_count = await repo.delete_for_user(
        current_user.id,
        category=category,
        current_user=current_user,
        group_ids=group_ids,
    )
    await db.flush()
    return ok(
        f"Cleared {deleted_count} notifications",
        {"deleted_count": deleted_count},
    )


@router.get("/{notification_id}")
async def get_notification(
    notification_id: UUID, current_user: CurrentUser, db: DBSession
):
    notification = await _get_accessible_notification_or_404(
        db, notification_id, current_user
    )
    return ok(
        "Notification fetched successfully",
        NotificationOut.model_validate(notification),
    )


@router.post("/{notification_id}/read")
async def mark_notification_read(
    notification_id: UUID, current_user: CurrentUser, db: DBSession
):
    notification = await _get_accessible_notification_or_404(
        db, notification_id, current_user
    )
    if not notification.is_read:
        notification.is_read = True
        notification.read_at = _now()
        await db.flush()
        await db.refresh(notification)
    return ok(
        "Notification marked as read", NotificationOut.model_validate(notification)
    )


@router.delete("/{notification_id}")
async def delete_notification(
    notification_id: UUID, current_user: CurrentUser, db: DBSession
):
    notification = await _get_accessible_notification_or_404(
        db, notification_id, current_user
    )
    await db.delete(notification)
    await db.flush()
    return ok(
        "Notification deleted successfully",
        {"deleted_id": str(notification_id)},
    )
