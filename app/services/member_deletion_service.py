"""Hard-deletion helpers for member, guest, and user accounts."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import delete, func, inspect as sa_inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.family import FamilyMember
from app.models.media import Media, MediaObject
from app.models.member import Member
from app.models.member_group import GroupMember, MemberGroupMembership
from app.models.notification import Notification
from app.models.otp_code import OtpCode
from app.models.user import User
from app.services import member_photo_service
from app.services.member_photo_service import MemberPhotoService

logger = logging.getLogger(__name__)


def _expunge_if_attached(db: AsyncSession, obj: object | None) -> None:
    if obj is not None and sa_inspect(obj).session is db.sync_session:
        db.expunge(obj)


def _phone_candidates(phone: str) -> list[str]:
    raw = phone.strip().replace(" ", "").replace("-", "")
    if not raw:
        return []
    local = raw.removeprefix("+91")
    if local.startswith("0") and len(local) > 10:
        local = local[1:]
    if len(local) == 10 and local.isdigit():
        return list({raw, local, f"+91{local}"})
    return list({raw, local})


async def _purge_owner_media(
    db: AsyncSession, owner_type: str, owner_id: UUID
) -> None:
    """Remove all Media rows (including soft-deleted) and stored objects for an owner."""
    rows = (
        await db.execute(
            select(Media).where(
                Media.owner_type == owner_type,
                Media.owner_id == owner_id,
            )
        )
    ).scalars().all()
    if not rows:
        return

    storage = member_photo_service.get_storage()
    object_keys: list[str] = []
    media_ids: list[UUID] = []
    for media in rows:
        media_ids.append(media.id)
        for key in (media.r2_object_key, media.thumb_object_key):
            cleaned = (key or "").strip()
            if not cleaned:
                continue
            object_keys.append(cleaned)
            try:
                storage.delete_object(cleaned)
            except Exception:
                logger.warning(
                    "Could not delete media object %s during account purge",
                    cleaned,
                    exc_info=True,
                )
        _expunge_if_attached(db, media)

    if object_keys:
        await db.execute(
            delete(MediaObject).where(MediaObject.object_key.in_(object_keys))
        )
    await db.execute(delete(Media).where(Media.id.in_(media_ids)))


async def hard_delete_account(
    db: AsyncSession,
    *,
    member: Member | None = None,
    user: User | None = None,
    actor_user_id: UUID | None = None,
    protect_actor: bool = False,
    delete_member_record: bool = True,
) -> None:
    """Permanently delete a member and/or user record and all related artifacts.

    Flushes pending audit/media work first, expunges the ORM objects so SQLAlchemy
    does not try to nullify non-nullable foreign keys on loaded relationships, and
    executes core ``DELETE`` statements so database ``ON DELETE CASCADE`` /
    ``SET NULL`` rules remove every trace of the record.
    """
    member_id = member.id if member is not None else None
    user_id = (
        user.id
        if user is not None
        else (member.user_id if member is not None else None)
    )
    user_phone = user.phone_number if user is not None else None
    if user_phone is None and user_id is not None:
        user_phone = (
            await db.execute(select(User.phone_number).where(User.id == user_id))
        ).scalar_one_or_none()

    delete_user = user_id is not None and (
        not protect_actor or user_id != actor_user_id
    )

    if member is not None and delete_member_record:
        await MemberPhotoService(db).remove_all(member)
        if member_id is not None:
            await _purge_owner_media(db, "member", member_id)

    if delete_user and user_id is not None:
        await _purge_owner_media(db, "user", user_id)

    await db.flush()

    if member_id is not None and delete_member_record:
        await db.execute(
            delete(MemberGroupMembership).where(
                MemberGroupMembership.member_id == member_id
            )
        )
        if user_id is not None and not delete_user:
            await db.execute(
                delete(GroupMember).where(GroupMember.user_id == user_id)
            )
        await db.execute(
            delete(Notification).where(
                Notification.entity_type == "member",
                Notification.entity_id == member_id,
            )
        )
        _expunge_if_attached(db, member)
        loaded_member = db.sync_session.identity_map.get((Member, (member_id,), None))
        _expunge_if_attached(db, loaded_member)
        await db.execute(delete(Member).where(Member.id == member_id))

    if delete_user and user_id is not None:
        await db.execute(
            delete(Notification).where(
                Notification.entity_id == user_id,
            )
        )
        await db.execute(delete(OtpCode).where(OtpCode.user_id == user_id))
        if user_phone:
            await db.execute(
                delete(OtpCode).where(
                    OtpCode.phone_number == user_phone,
                    OtpCode.user_id.is_(None),
                )
            )
        _expunge_if_attached(db, user)
        loaded_user = db.sync_session.identity_map.get((User, (user_id,), None))
        _expunge_if_attached(db, loaded_user)
        await db.execute(delete(User).where(User.id == user_id))

    await db.flush()


async def hard_delete_rejected_account(
    db: AsyncSession,
    *,
    member: Member | None = None,
    user: User | None = None,
    actor_user_id: UUID | None = None,
) -> None:
    """Permanently delete a rejected member and/or user record and related artifacts."""
    await hard_delete_account(
        db,
        member=member,
        user=user,
        actor_user_id=actor_user_id,
        protect_actor=True,
        delete_member_record=True,
    )


async def purge_soft_deleted_conflicts(
    db: AsyncSession,
    *,
    phones: Sequence[str] = (),
    emails: Sequence[str] = (),
) -> None:
    """Purge legacy soft-deleted users/members whose phone or email would collide."""
    phone_candidates: list[str] = []
    for phone in phones:
        if phone and phone.strip():
            for cand in _phone_candidates(phone):
                if cand not in phone_candidates:
                    phone_candidates.append(cand)

    clean_emails = list(
        {e.strip().lower() for e in emails if e and e.strip()}
    )

    if not phone_candidates and not clean_emails:
        return

    user_filters = []
    if phone_candidates:
        user_filters.append(func.trim(User.phone_number).in_(phone_candidates))
    if clean_emails:
        user_filters.append(func.lower(func.trim(User.email)).in_(clean_emails))

    stale_users = (
        await db.execute(
            select(User).where(User.is_deleted.is_(True), or_(*user_filters))
        )
    ).scalars().all()

    for stale_user in stale_users:
        linked_member = (
            await db.execute(
                select(Member).where(Member.user_id == stale_user.id)
            )
        ).scalar_one_or_none()
        delete_linked_member = bool(
            linked_member is not None and linked_member.is_deleted
        )
        await hard_delete_account(
            db,
            member=linked_member if delete_linked_member else None,
            user=stale_user,
            delete_member_record=delete_linked_member,
        )

    member_filters = []
    if phone_candidates:
        spouse_fam_match = (
            select(FamilyMember.id)
            .where(
                FamilyMember.member_id == Member.id,
                func.trim(FamilyMember.contact_phone).in_(phone_candidates),
            )
            .exists()
        )
        member_filters.extend(
            [
                func.trim(Member.contact_phone).in_(phone_candidates),
                func.trim(Member.profile_data["phone"].astext).in_(phone_candidates),
                func.trim(Member.profile_data["mobile_number"].astext).in_(
                    phone_candidates
                ),
                func.trim(Member.profile_data["spouse_mobile"].astext).in_(
                    phone_candidates
                ),
                spouse_fam_match,
            ]
        )
    if clean_emails:
        member_filters.append(
            func.lower(func.trim(Member.contact_email)).in_(clean_emails)
        )

    if not member_filters:
        return

    stale_members = (
        await db.execute(
            select(Member).where(Member.is_deleted.is_(True), or_(*member_filters))
        )
    ).scalars().all()

    for stale_member in stale_members:
        linked_user = (
            await db.get(User, stale_member.user_id)
            if stale_member.user_id is not None
            else None
        )
        delete_linked_user = bool(
            linked_user is not None and linked_user.is_deleted
        )
        await hard_delete_account(
            db,
            member=stale_member,
            user=linked_user if delete_linked_user else None,
            delete_member_record=True,
        )
