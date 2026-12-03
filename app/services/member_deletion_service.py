"""Hard-deletion helper for rejected member and guest registrations."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import delete, inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.member import Member
from app.models.notification import Notification
from app.models.user import User
from app.services.member_photo_service import MemberPhotoService


def _expunge_if_attached(db: AsyncSession, obj: object | None) -> None:
    if obj is not None and sa_inspect(obj).session is db.sync_session:
        db.expunge(obj)


async def hard_delete_rejected_account(
    db: AsyncSession,
    *,
    member: Member | None = None,
    user: User | None = None,
    actor_user_id: UUID | None = None,
) -> None:
    """Permanently delete a rejected member and/or user record and related artifacts.

    Flushes pending audit/media work first, expunges the ORM objects so SQLAlchemy
    does not try to nullify non-nullable foreign keys on loaded relationships, and
    executes core ``DELETE`` statements so database ``ON DELETE CASCADE`` /
    ``SET NULL`` rules remove every trace of the rejected record.
    """
    member_id = member.id if member is not None else None
    user_id = (
        user.id
        if user is not None
        else (member.user_id if member is not None else None)
    )

    if member is not None:
        await MemberPhotoService(db).remove_all(member)

    await db.flush()

    if member_id is not None:
        await db.execute(
            delete(Notification).where(
                Notification.entity_type == "member",
                Notification.entity_id == member_id,
            )
        )
        _expunge_if_attached(db, member)
        await db.execute(delete(Member).where(Member.id == member_id))

    if user_id is not None and user_id != actor_user_id:
        await db.execute(
            delete(Notification).where(
                Notification.entity_id == user_id,
            )
        )
        _expunge_if_attached(db, user)
        loaded_user = db.sync_session.identity_map.get((User, (user_id,), None))
        _expunge_if_attached(db, loaded_user)
        await db.execute(delete(User).where(User.id == user_id))

    await db.flush()
