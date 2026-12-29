"""Group active-status helpers, multi-group access checks, and token revocation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import RoleName, resolve_role_name
from app.core.exceptions import ForbiddenException
from app.models.group import SocialGroup
from app.models.member import Member
from app.models.member_group import GroupMember, MemberGroupMembership
from app.models.user import User
from app.repositories.user_repository import UserRepository
from app.schemas.user import UserOut

if TYPE_CHECKING:
    pass


def is_group_active(group: SocialGroup | None) -> bool:
    """Return True when a group exists, is not soft-deleted, and is active."""
    if group is None or getattr(group, "is_deleted", False):
        return False
    if not bool(getattr(group, "is_active", True)):
        return False
    status = getattr(group, "status", "ACTIVE")
    if status is not None and str(status).strip().upper() != "ACTIVE":
        return False
    return True


def active_group_conditions() -> tuple:
    """SQLAlchemy filter clauses matching active, non-deleted groups."""
    return (
        SocialGroup.is_deleted.is_(False),
        SocialGroup.is_active.is_(True),
        func.upper(func.trim(SocialGroup.status)) == "ACTIVE",
    )


async def filter_active_group_ids(
    db: AsyncSession, group_ids: set[UUID] | list[UUID]
) -> set[UUID]:
    """Keep only the IDs from ``group_ids`` that belong to active groups."""
    if not group_ids:
        return set()
    result = await db.execute(
        select(SocialGroup.id).where(
            SocialGroup.id.in_(set(group_ids)),
            *active_group_conditions(),
        )
    )
    return set(result.scalars().all())


@dataclass(frozen=True)
class UserGroupStatus:
    """Resolved group-activity state for a user across all group memberships."""

    has_any_groups: bool
    active_groups: list[SocialGroup]
    effective_primary: SocialGroup | None
    administered_group_inactive: bool = False


async def _find_member_for_user(db: AsyncSession, user: User) -> Member | None:
    result = await db.execute(
        select(Member).where(
            Member.user_id == user.id,
            Member.is_deleted.is_(False),
        )
    )
    member = result.scalar_one_or_none()
    if member is None and user.phone_number:
        phone_result = await db.execute(
            select(Member).where(
                Member.contact_phone == user.phone_number,
                Member.is_deleted.is_(False),
            )
        )
        member = phone_result.scalars().first()
    return member


async def get_user_group_status(
    db: AsyncSession, user: User, *, use_cache: bool = True
) -> UserGroupStatus:
    """Resolve all active groups (in priority order) for ``user``."""
    if use_cache:
        cached = getattr(user, "_cached_user_group_status", None)
        if cached is not None:
            return cached

    role = resolve_role_name(user.role.name) if user.role else None
    if role in (RoleName.SUPER_ADMIN, RoleName.GUEST):
        status = UserGroupStatus(
            has_any_groups=False,
            active_groups=[],
            effective_primary=None,
            administered_group_inactive=False,
        )
        if use_cache:
            user._cached_user_group_status = status  # type: ignore[attr-defined]
        return status

    if role is RoleName.GROUP_ADMIN:
        admin_group_id = user.group_id
        if admin_group_id is None:
            member = await _find_member_for_user(db, user)
            admin_group_id = member.group_id if member is not None else None
        if admin_group_id is None:
            status = UserGroupStatus(
                has_any_groups=False,
                active_groups=[],
                effective_primary=None,
                administered_group_inactive=False,
            )
        else:
            grp_res = await db.execute(
                select(SocialGroup).where(
                    SocialGroup.id == admin_group_id,
                    SocialGroup.is_deleted.is_(False),
                )
            )
            group = grp_res.scalar_one_or_none()
            if group is None:
                status = UserGroupStatus(
                    has_any_groups=False,
                    active_groups=[],
                    effective_primary=None,
                    administered_group_inactive=False,
                )
            elif not is_group_active(group):
                status = UserGroupStatus(
                    has_any_groups=True,
                    active_groups=[],
                    effective_primary=None,
                    administered_group_inactive=True,
                )
            else:
                status = UserGroupStatus(
                    has_any_groups=True,
                    active_groups=[group],
                    effective_primary=group,
                    administered_group_inactive=False,
                )
        if use_cache:
            user._cached_user_group_status = status  # type: ignore[attr-defined]
        return status

    ordered_ids: list[UUID] = []
    seen: set[UUID] = set()

    def _add(gid: UUID | None) -> None:
        if gid is not None and gid not in seen:
            seen.add(gid)
            ordered_ids.append(gid)

    member = await _find_member_for_user(db, user)
    if member is not None:
        mgm_res = await db.execute(
            select(MemberGroupMembership.group_id)
            .where(MemberGroupMembership.member_id == member.id)
            .order_by(
                MemberGroupMembership.priority.asc(),
                MemberGroupMembership.created_at.asc(),
            )
        )
        for gid in mgm_res.scalars().all():
            _add(gid)

    gm_res = await db.execute(
        select(GroupMember.group_id)
        .where(GroupMember.user_id == user.id)
        .order_by(GroupMember.is_primary.desc(), GroupMember.created_at.asc())
    )
    for gid in gm_res.scalars().all():
        _add(gid)

    if member is not None:
        _add(member.group_id)
    _add(user.group_id)

    if not ordered_ids:
        status = UserGroupStatus(
            has_any_groups=False,
            active_groups=[],
            effective_primary=None,
            administered_group_inactive=False,
        )
        if use_cache:
            user._cached_user_group_status = status  # type: ignore[attr-defined]
        return status

    grp_res = await db.execute(
        select(SocialGroup).where(
            SocialGroup.id.in_(ordered_ids),
            SocialGroup.is_deleted.is_(False),
        )
    )
    groups_by_id = {g.id: g for g in grp_res.scalars().all()}
    ordered_groups = [groups_by_id[gid] for gid in ordered_ids if gid in groups_by_id]
    if not ordered_groups:
        status = UserGroupStatus(
            has_any_groups=False,
            active_groups=[],
            effective_primary=None,
            administered_group_inactive=False,
        )
    else:
        active_groups = [g for g in ordered_groups if is_group_active(g)]
        status = UserGroupStatus(
            has_any_groups=True,
            active_groups=active_groups,
            effective_primary=active_groups[0] if active_groups else None,
            administered_group_inactive=False,
        )
    if use_cache:
        user._cached_user_group_status = status  # type: ignore[attr-defined]
    return status


async def assert_user_group_access(
    db: AsyncSession, user: User
) -> UserGroupStatus:
    """Reject access if the user's administered group or all joined groups are inactive."""
    status = await get_user_group_status(db, user)
    if status.administered_group_inactive:
        raise ForbiddenException(
            "Your group is currently inactive. Please contact the administrator."
        )
    if status.has_any_groups and not status.active_groups:
        raise ForbiddenException(
            "Your group is currently inactive. You cannot log in until the group is activated."
        )
    return status


async def resolve_user_out(db: AsyncSession, user: User) -> UserOut:
    """Serialize ``User`` while pointing ``group_id``/``group_name`` at an active group."""
    out = UserOut.model_validate(user)
    role = resolve_role_name(user.role.name) if user.role else None
    if role in (RoleName.SUPER_ADMIN, RoleName.GUEST, RoleName.GROUP_ADMIN):
        return out

    if user.group is not None and is_group_active(user.group):
        return out

    status = await get_user_group_status(db, user)
    if status.effective_primary is not None:
        out.group_id = status.effective_primary.id
        out.group_name = status.effective_primary.name
    else:
        out.group_id = None
        out.group_name = None
    return out


async def revoke_tokens_for_deactivated_group(
    db: AsyncSession, group_id: UUID
) -> list[UUID]:
    """Invalidate active sessions for users left without an active group."""
    candidate_ids: set[UUID] = set()

    direct_users = await db.execute(
        select(User.id).where(
            User.group_id == group_id,
            User.is_deleted.is_(False),
        )
    )
    candidate_ids.update(direct_users.scalars().all())

    member_users = await db.execute(
        select(Member.user_id).where(
            Member.user_id.is_not(None),
            Member.is_deleted.is_(False),
            or_(
                Member.group_id == group_id,
                Member.id.in_(
                    select(MemberGroupMembership.member_id).where(
                        MemberGroupMembership.group_id == group_id
                    )
                ),
            ),
        )
    )
    candidate_ids.update(uid for uid in member_users.scalars().all() if uid is not None)

    gm_users = await db.execute(
        select(GroupMember.user_id).where(GroupMember.group_id == group_id)
    )
    candidate_ids.update(gm_users.scalars().all())

    if not candidate_ids:
        return []

    users_res = await db.execute(
        select(User).where(
            User.id.in_(candidate_ids),
            User.is_deleted.is_(False),
        )
    )
    users = list(users_res.scalars().all())

    to_revoke: list[UUID] = []
    for candidate in users:
        role = resolve_role_name(candidate.role.name) if candidate.role else None
        if role in (RoleName.SUPER_ADMIN, RoleName.GUEST):
            continue
        status = await get_user_group_status(db, candidate, use_cache=False)
        if status.administered_group_inactive or (
            status.has_any_groups and not status.active_groups
        ):
            to_revoke.append(candidate.id)

    if to_revoke:
        await UserRepository(db).revoke_all_tokens_for_user_ids(to_revoke)
    return to_revoke
