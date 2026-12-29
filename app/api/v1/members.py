from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from sqlalchemy import and_, case, func, or_, select

from app.core.constants import AuditAction, MemberStatus, RoleName, resolve_role_name
from app.core.exceptions import (
    AlreadyExistsException,
    BadRequestException,
    ForbiddenException,
    NotFoundException,
)
from app.core.permissions import Permission
from app.core.redis import invalidate_group_cache, invalidate_member_cache, redis_client
from app.core.responses import created, ok, paginated
from app.core.security import hash_password
from app.core.scope import (
    assert_member_access,
    get_access_scope,
    get_admin_scope,
    member_group_ids,
    member_in_group,
)
from app.dependencies import CurrentUser, DBSession, require_permission
from app.models.group import SocialGroup
from app.models.member import Member
from app.models.member_group import GroupMember, MemberGroupMembership
from app.models.user import Role, User
from app.repositories.user_repository import UserRepository
from app.services.group_id_service import assign_member_id
from app.utils.helpers import sanitize_search_query
from app.utils.validators import normalize_phone_number, validate_password
from app.repositories.member_repository import (
    LEGACY_ROLE_ALIASES,
    MEMBER_PROFILE_LOADS,
    TRUSTEE_ROLES,
    MemberRepository,
    designation_filter,
    find_matched_spouse_name,
    group_name_filter,
    is_admin_designation,
    is_recognised_post_holder_designation,
    member_group_filter,
    member_groups_filter,
    post_holder_filter,
)
from app.schemas.member import (
    MemberApproveRequest,
    MemberCreate,
    MemberListItemOut,
    MemberOut,
    MemberUpdate,
)
from app.services import member_group_service as memberships
from app.services.audit_service import AuditService
from app.services.member_deletion_service import (
    hard_delete_account,
    hard_delete_rejected_account,
    purge_soft_deleted_conflicts,
)
from app.services.group_status_service import (
    active_group_conditions,
    filter_active_group_ids,
    is_group_active,
)
from app.services.member_photo_service import SLOTS, MemberPhotoService
from app.services.profile_service import ProfileService
from app.utils.file_upload import MAX_IMAGE_SIZE

router = APIRouter(prefix="/members", tags=["Members"])

READ = Depends(require_permission(Permission.MEMBER_READ))
CREATE = Depends(require_permission(Permission.MEMBER_CREATE))
UPDATE = Depends(require_permission(Permission.MEMBER_UPDATE))
DELETE = Depends(require_permission(Permission.MEMBER_DELETE))
APPROVE = Depends(require_permission(Permission.MEMBER_APPROVE))


def _member_out(member: Member) -> MemberOut:
    """The member record plus the linked group's name.

    ``group_name`` is derived from ``group_id`` (the admin-panel group). A
    soft-deleted group is treated as absent so the name never outlives the
    group. ``member.group`` must be eager loaded by the caller.
    """
    out = MemberOut.model_validate(member)
    group = member.group
    if group is not None and group.is_deleted:
        group = None
    out.group_name = group.name if group else None
    if group:
        out.group_id = group.id
        out.group_code = group.group_id
    elif member.group_id:
        out.group_id = member.group_id
    raw_profile_group = (
        (member.profile_data or {}).get("social_group_association_name")
        or (member.profile_data or {}).get("social_group_name")
    )
    out.social_group_name = out.group_name or raw_profile_group
    out.social_group_association_name = raw_profile_group or out.group_name
    out.member_id = member.id
    out.status = member.membership_status
    if not out.blood_group:
        out.blood_group = (member.profile_data or {}).get("blood_group")

    is_guest = (
        (member.profile_data or {}).get("tag") == "GUEST"
        or (member.profile_data or {}).get("role") == "GUEST"
        or (
            hasattr(member, "user")
            and member.user
            and member.user.role
            and resolve_role_name(member.user.role.name) == RoleName.GUEST
        )
    )
    out.tag = "GUEST" if is_guest else "MEMBER"
    return out


def _member_list_item(
    member: Member,
    profiles: ProfileService,
    *,
    include_inactive: bool = False,
) -> MemberListItemOut:
    out_dict = _member_out(member).model_dump()
    prof_dict = profiles.get_profile_dict(member)
    merged = {**out_dict, **prof_dict}
    if not merged.get("date_of_birth") and merged.get("member_dob"):
        merged["date_of_birth"] = merged["member_dob"]
    elif not merged.get("member_dob") and merged.get("date_of_birth"):
        merged["member_dob"] = merged["date_of_birth"]
    merged["member_id"] = member.id
    merged["status"] = member.membership_status
    is_admin_account = bool(
        member.user is not None
        and getattr(member.user, "role", None) is not None
        and resolve_role_name(member.user.role.name) in TRUSTEE_ROLES
    )
    post_title = member.post_holder_title
    prof_desig = merged.get("group_designation")
    if not is_admin_account:
        if is_admin_designation(post_title):
            post_title = None
        if isinstance(prof_desig, str) and is_admin_designation(prof_desig):
            merged["group_designation"] = None
            prof_desig = None
    has_valid_office = bool(
        (post_title and post_title.strip())
        or is_recognised_post_holder_designation(
            prof_desig if isinstance(prof_desig, str) else None
        )
    )
    merged["is_post_holder"] = bool(
        member.is_post_holder and (is_admin_account or has_valid_office)
    )
    merged["post_holder_title"] = post_title
    if not merged.get("phone_number"):
        merged["phone_number"] = member.contact_phone
    if not merged.get("email"):
        merged["email"] = member.contact_email
    groups, primary_info = profiles.get_member_groups_info(
        member, include_inactive=include_inactive
    )
    merged["groups"] = groups
    if primary_info.get("group_id"):
        merged["group_id"] = primary_info["group_id"]
    if primary_info.get("group_name"):
        merged["group_name"] = primary_info["group_name"]
        merged["social_group_name"] = primary_info["group_name"]
    raw_sheet_group = (
        (member.profile_data or {}).get("social_group_association_name")
        or (member.profile_data or {}).get("social_group_name")
    )
    fallback_primary_active = (
        not include_inactive
        and bool(primary_info.get("group_id"))
        and primary_info.get("group_id") != (str(member.group_id) if member.group_id else None)
    )
    if fallback_primary_active:
        merged["social_group_association_name"] = primary_info["group_name"]
    else:
        merged["social_group_association_name"] = (
            raw_sheet_group or merged.get("social_group_name") or merged.get("group_name")
        )
    if not merged.get("social_group_name"):
        merged["social_group_name"] = merged["social_group_association_name"]
    if primary_info.get("membership_number"):
        merged["membership_number"] = primary_info["membership_number"]
    elif not primary_info and not include_inactive and (
        (member.group is not None and not is_group_active(member.group))
        or bool(getattr(member, "group_memberships", None))
    ):
        merged["group_id"] = None
        merged["group_name"] = None
        merged["social_group_name"] = None
        merged["social_group_association_name"] = None
        merged["membership_number"] = None
    merged["tag"] = out_dict.get("tag") or ("GUEST" if (member.profile_data or {}).get("tag") == "GUEST" else "MEMBER")
    return MemberListItemOut(**merged)


def _member_list_item_out(
    member: Member,
    profiles: ProfileService,
    show_profile_complete: bool = True,
    *,
    include_inactive: bool = False,
) -> MemberListItemOut:
    """Wrapper around ``_member_list_item`` that hides ``is_profile_complete``
    for non-Super Admin callers.

    ``show_profile_complete=True`` (Super Admin) → field included as-is.
    ``show_profile_complete=False`` (Group Admin, Member) → field set to None
    so it never leaks to the frontend.
    """
    item = _member_list_item(
        member, profiles, include_inactive=include_inactive
    )
    if not show_profile_complete:
        # is_profile_complete visible only to Super Admin in the list view.
        item.is_profile_complete = False  # type: ignore[assignment]
    return item


def _split_full_name(full_name: str) -> tuple[str, str]:
    parts = full_name.split()
    if not parts:
        return full_name, ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], parts[-1]


async def _reload_member(db: DBSession, member_id: UUID) -> Member:
    """Reload a member with the freshest columns and every relationship the
    profile view needs (``group``/``location`` are loaded lazily by default)."""
    result = await db.execute(
        select(Member)
        .options(*MEMBER_PROFILE_LOADS)
        .where(Member.id == member_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def _get_member(db: DBSession, identifier: UUID) -> Member | None:
    """Load a member that exists and has not been deleted, relations included.

    Supports lookup by either Member.id or Member.user_id.
    """
    result = await db.execute(
        select(Member)
        .options(*MEMBER_PROFILE_LOADS)
        .where(
            (Member.id == identifier) | (Member.user_id == identifier),
            Member.is_deleted.is_(False),
        )
        .order_by(case((Member.id == identifier, 1), else_=2))
        .limit(1)
    )
    return result.scalar_one_or_none()


def _photo_response(message: str, photo_url: str | None, **data) -> dict:
    """Photo envelope: the URL is in ``data`` and repeated at the top level so
    the panel can read either shape. Matches the profile photo route, which
    answers 200 with the URL as well."""
    payload = ok(message, {"photo_url": photo_url, **data})
    payload["photo_url"] = photo_url
    return payload


@router.get("", dependencies=[READ])
async def list_members(
    db: DBSession,
    current_user: CurrentUser,
    group_id: UUID | None = Query(default=None),
    group_name: str | None = Query(default=None, max_length=100),
    my_groups_only: bool = Query(default=False),
    status: str | None = Query(default=None),
    query: str | None = Query(default=None, max_length=200),
    q: str | None = Query(default=None, max_length=200),
    search: str | None = Query(default=None, max_length=200),
    role: str | None = Query(
        default=None,
        max_length=50,
        description="Optional role filter (e.g. GROUP_ADMIN, SUPER_ADMIN).",
    ),
    trustee_only: bool = Query(
        default=False,
        description="Only the post holders of their group: members whose linked "
        "account is a GROUP_ADMIN/SUPER_ADMIN or whose group designation is a "
        "recognised office (President, Secretary, Treasurer, ...).",
    ),
    designation: str | None = Query(
        default=None,
        max_length=255,
        description="Only the members holding this exact group designation "
        "(case-insensitive).",
    ),
    tag: str | None = Query(
        default=None,
        max_length=50,
        description="Filter by tag: GUEST or MEMBER",
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    repo = MemberRepository(db)
    profiles = ProfileService(db)
    scope = await get_access_scope(db, current_user)
    caller_role = resolve_role_name(current_user.role.name) if current_user.role else None
    group_name = (group_name or "").strip() or None
    raw_query = query if query is not None else (q if q is not None else search)
    clean_query = sanitize_search_query(raw_query) if raw_query else ""

    resolved_role_filter: RoleName | None = None
    if (role or "").strip():
        resolved_role_filter = resolve_role_name(role)
        if resolved_role_filter is None:
            raise BadRequestException("Unknown role filter")

    # Enforce status visibility:
    # - Non-admins (MEMBER) can only ever see APPROVED members.
    # - Search queries default to APPROVED unless an authorized admin explicitly asks for another status.
    req_status = status.strip().upper() if status and status.strip() else None
    if req_status is not None and req_status != MemberStatus.APPROVED.value:
        if caller_role == RoleName.SUPER_ADMIN:
            effective_status: str | None = req_status
            effective_group: UUID | None = group_id
        elif caller_role == RoleName.GROUP_ADMIN:
            if group_id is not None and group_id != scope.group_id:
                raise ForbiddenException("Operation is limited to your own group")
            effective_status = req_status
            effective_group = scope.group_id
        else:
            raise ForbiddenException("Only admins can view non-approved members")
    elif req_status == MemberStatus.APPROVED.value:
        effective_status = MemberStatus.APPROVED.value
        effective_group = group_id
    else:
        # Status omitted: default to APPROVED for non-SUPER_ADMIN callers; SUPER_ADMIN sees all statuses unless passed
        effective_group = group_id
        if caller_role != RoleName.SUPER_ADMIN:
            effective_status = MemberStatus.APPROVED.value
        else:
            effective_status = None

    include_inactive = caller_role == RoleName.SUPER_ADMIN
    my_group_ids: set[UUID] | None = None
    if my_groups_only:
        my_group_ids = set()
        if scope.group_id is not None:
            my_group_ids.add(scope.group_id)
        if current_user.group_id is not None:
            my_group_ids.add(current_user.group_id)
        if scope.member_id is not None:
            my_group_ids.update(
                await member_group_ids(
                    db, scope.member_id, active_only=not include_inactive
                )
            )
        gm_res = await db.execute(
            select(GroupMember.group_id).where(GroupMember.user_id == current_user.id)
        )
        my_group_ids.update(gm_res.scalars().all())
        if not include_inactive:
            my_group_ids = await filter_active_group_ids(db, my_group_ids)
        if effective_group is not None:
            my_group_ids = {effective_group} if effective_group in my_group_ids else set()

    if effective_group is not None and not include_inactive:
        if not await filter_active_group_ids(db, {effective_group}):
            return paginated(
                "Members fetched successfully",
                [],
                {
                    "page": page,
                    "page_size": page_size,
                    "total": 0,
                    "total_pages": 0,
                },
            )

    # profile_completeness is only visible to Super Admin in the list view.
    show_profile_complete = scope.unrestricted
    tag_clean = tag.strip().upper() if tag and tag.strip() else None

    cache_key = (
        f"cache:members:unrestricted:{show_profile_complete}:"
        f"uid:{current_user.id if my_groups_only else 'any'}:"
        f"myg:{my_groups_only}:eff_g:{effective_group or 'none'}:gname:{group_name or 'none'}:"
        f"status:{effective_status or 'all'}:q:{clean_query or 'all'}:role:{resolved_role_filter.value if resolved_role_filter else 'all'}:"
        f"trustee:{trustee_only}:desig:{designation or 'all'}:tag:{tag_clean or 'all'}:page:{page}:size:{page_size}"
    )
    cached = await redis_client.get_json(cache_key)
    if cached is not None:
        return cached

    if clean_query:
        members, total = await repo.search_detailed(
            clean_query,
            group_id=effective_group,
            group_ids=my_group_ids,
            membership_status=effective_status,
            group_name=group_name,
            designation=designation if (designation or "").strip() else None,
            trustee_only=trustee_only,
            role=resolved_role_filter,
            exclude_guests=(tag_clean != "GUEST"),
            limit=page_size,
            offset=(page - 1) * page_size,
        )
        if tag_clean == "GUEST":
            members = [
                m for m in members
                if (m.profile_data or {}).get("tag") == "GUEST"
                or (m.profile_data or {}).get("role") == "GUEST"
            ]
        serialized = []
        for m in members:
            item = _member_list_item_out(
                m,
                profiles,
                show_profile_complete,
                include_inactive=include_inactive,
            )
            item.matched_spouse_name = find_matched_spouse_name(m, clean_query)
            serialized.append(item.model_dump(mode="json"))
        total_pages = (total + page_size - 1) // page_size if total > 0 else 0
        res = paginated(
            "Members fetched successfully",
            serialized,
            {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": total_pages,
            },
        )
        await redis_client.set_json(cache_key, res, ttl=600)
        return res

    stmt = (
        select(Member)
        .where(Member.is_deleted.is_(False))
        .options(*MEMBER_PROFILE_LOADS)
    )
    stmt = repo.apply_filters(
        stmt,
        {
            k: v
            for k, v in {
                "group_id": effective_group,
                "membership_status": effective_status,
            }.items()
            if v is not None
        },
    )
    if my_group_ids is not None:
        stmt = stmt.where(member_groups_filter(my_group_ids))
    if tag_clean == "GUEST":
        stmt = stmt.where(
            or_(
                Member.profile_data["tag"].astext == "GUEST",
                Member.profile_data["role"].astext == "GUEST",
                Member.user_id.in_(
                    select(User.id)
                    .join(Role, User.role_id == Role.id)
                    .where(Role.name == RoleName.GUEST.value)
                ),
            )
        )
    else:
        stmt = stmt.where(
            and_(
                or_(
                    Member.profile_data["tag"].astext.is_(None),
                    Member.profile_data["tag"].astext != "GUEST",
                ),
                or_(
                    Member.profile_data["role"].astext.is_(None),
                    Member.profile_data["role"].astext != "GUEST",
                ),
                or_(
                    Member.user_id.is_(None),
                    Member.user_id.not_in(
                        select(User.id)
                        .join(Role, User.role_id == Role.id)
                        .where(Role.name == RoleName.GUEST.value)
                    ),
                ),
            )
        )
    if group_name:
        stmt = stmt.where(group_name_filter(group_name))
    if trustee_only:
        stmt = stmt.where(post_holder_filter(role=resolved_role_filter, group_id=effective_group))
    elif resolved_role_filter is not None:
        labels = {resolved_role_filter.value} | {
            lbl for lbl, res_role in LEGACY_ROLE_ALIASES.items() if res_role is resolved_role_filter
        }
        stmt = stmt.where(
            Member.user_id.in_(
                select(User.id)
                .join(Role, User.role_id == Role.id)
                .where(func.upper(func.trim(Role.name)).in_(labels))
            )
        )
    if (designation or "").strip():
        stmt = stmt.where(designation_filter(designation.strip()))
    total = (
        await db.execute(select(func.count()).select_from(stmt.subquery()))
    ).scalar_one()
    result = await db.execute(
        stmt.order_by(Member.first_name.asc(), Member.last_name.asc(), Member.id.asc())
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    items = list(result.scalars().all())
    total_pages = (total + page_size - 1) // page_size if total > 0 else 0
    res = paginated(
        "Members fetched successfully",
        [
            _member_list_item_out(
                i,
                profiles,
                show_profile_complete,
                include_inactive=include_inactive,
            ).model_dump(mode="json")
            for i in items
        ],
        {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        },
    )
    await redis_client.set_json(cache_key, res, ttl=600)
    return res


@router.post("", dependencies=[CREATE])
async def create_member(body: MemberCreate, current_user: CurrentUser, db: DBSession):
    repo = MemberRepository(db)
    norm_phone = normalize_phone_number(body.phone_number)
    in_use, _ = await repo.check_phone_in_use(norm_phone, exclude_user_id=body.user_id)
    if in_use:
        raise AlreadyExistsException(
            "This phone number is already registered or in use by another member."
        )

    if body.spouse_mobile and body.spouse_mobile.strip():
        norm_spouse = normalize_phone_number(body.spouse_mobile.strip())
        if norm_spouse == norm_phone:
            raise AlreadyExistsException(
                "Member mobile and spouse mobile cannot be the same number."
            )
        spouse_in_use, _ = await repo.check_phone_in_use(
            norm_spouse, exclude_user_id=body.user_id
        )
        if spouse_in_use:
            raise AlreadyExistsException(
                "Spouse mobile number is already registered or in use "
                "by another member."
            )

    if body.contact_phone and body.contact_phone.strip():
        norm_contact = normalize_phone_number(body.contact_phone.strip())
        if norm_contact != norm_phone:
            contact_in_use, _ = await repo.check_phone_in_use(
                norm_contact, exclude_user_id=body.user_id
            )
            if contact_in_use:
                raise AlreadyExistsException(
                    "Contact phone number is already registered or in use "
                    "by another member."
                )

    purge_phones = [norm_phone]
    if body.spouse_mobile and body.spouse_mobile.strip():
        purge_phones.append(normalize_phone_number(body.spouse_mobile.strip()))
    if body.contact_phone and body.contact_phone.strip():
        purge_phones.append(normalize_phone_number(body.contact_phone.strip()))
    purge_emails = (
        [body.contact_email.strip().lower()]
        if body.contact_email and body.contact_email.strip()
        else []
    )
    await purge_soft_deleted_conflicts(db, phones=purge_phones, emails=purge_emails)

    # Only enforced when the admin links an account; imported community members
    # legitimately have no User at all.
    if body.user_id is not None:
        if await repo.get_by_user_id(body.user_id):
            raise BadRequestException("A member profile already exists for this user")
        if body.password and body.password.strip():
            validate_password(body.password.strip())
            user = await db.get(User, body.user_id)
            if user:
                user.password_hash = hash_password(body.password.strip())
    elif body.password and body.password.strip():
        validate_password(body.password.strip())
        norm_phone = normalize_phone_number(body.phone_number)
        user_repo = UserRepository(db)
        user = await user_repo.get_by_phone(norm_phone)
        if user is None and body.contact_email:
            user = await user_repo.get_by_email(body.contact_email.strip().lower())
        if user is None:
            role_res = await db.execute(
                select(Role).where(Role.name == RoleName.MEMBER.value)
            )
            member_role = role_res.scalar_one_or_none()
            user = await user_repo.create(
                email=body.contact_email.strip().lower() if body.contact_email else None,
                full_name=body.full_name.strip(),
                phone_number=norm_phone,
                password_hash=hash_password(body.password.strip()),
                is_active=True,
                role_id=member_role.id if member_role else None,
            )
        else:
            user.password_hash = hash_password(body.password.strip())
        body.user_id = user.id
    data = body.member_columns()
    if body.user_id is not None:
        data["user_id"] = body.user_id
    first_name, last_name = _split_full_name(body.full_name)
    data["first_name"] = data.get("first_name") or first_name
    data["last_name"] = data.get("last_name") or last_name
    data.pop("group_id", None)
    data.pop("membership_number", None)
    group_ids = body.requested_group_ids()
    scope = await get_admin_scope(db, current_user)
    if scope is not None:
        if not group_ids:
            group_ids = [scope]
        elif any(group_id != scope for group_id in group_ids):
            raise ForbiddenException("Operation is limited to your own group")
    member = await repo.create(**data)
    for group_id in group_ids:
        group = await db.get(SocialGroup, group_id)
        if group is None or group.is_deleted:
            raise BadRequestException("Social group not found")
        await memberships.add_membership(db, member, group)
    profiles = ProfileService(db)
    await profiles.apply_values(member, body.profile_values())
    await AuditService(db).log(
        AuditAction.MEMBER_CREATE, entity_type="member", entity_id=member.id
    )
    await db.flush()
    await invalidate_member_cache()
    if group_ids or "group_designation" in body.model_fields_set:
        await invalidate_group_cache()
    return created(
        "Member created successfully",
        _member_list_item(await _reload_member(db, member.id), profiles),
    )


@router.get("/social-groups", dependencies=[READ])
async def list_social_group_names(db: DBSession, current_user: CurrentUser):
    """Distinct social-group names the member directory can filter by.

    The name is stored either as free text in ``members.profile_data`` or on a
    linked ``social_groups`` row, so both sources are collected - the panel's
    group filter must offer exactly the values members actually carry. This
    route is declared before ``GET /{member_id}`` so ``social-groups`` is never
    read as a member id."""
    scope = await get_access_scope(db, current_user)
    conditions = [Member.is_deleted.is_(False)]
    if not scope.unrestricted and scope.group_id is not None:
        conditions.append(member_group_filter(scope.group_id))
    if (
        not scope.unrestricted
        and scope.group_id is None
        and scope.member_id is not None
    ):
        conditions.append(Member.id == scope.member_id)

    profile_names = (
        await db.execute(
            select(
                func.distinct(Member.profile_data["social_group_name"].astext)
            ).where(
                *conditions,
                Member.profile_data["social_group_name"].astext.isnot(None),
                Member.profile_data["social_group_name"].astext != "",
            )
        )
    ).scalars()
    linked_stmt = (
        select(func.distinct(SocialGroup.name))
        .join(
            MemberGroupMembership,
            MemberGroupMembership.group_id == SocialGroup.id,
        )
        .join(Member, Member.id == MemberGroupMembership.member_id)
        .where(*conditions, SocialGroup.is_deleted.is_(False))
    )
    if not scope.unrestricted:
        linked_stmt = linked_stmt.where(*active_group_conditions())
    linked_names = (await db.execute(linked_stmt)).scalars()
    # Free-text intake stores the same group under many spellings ("Jssg
    # professional unity", "JSSG PROFESSIONAL UNITY", ...). Collapsing names
    # that differ only by case or padding keeps the Members filter and the
    # panel's group directory free of duplicate rows. One representative per
    # case-folded key survives - the deterministic first after a case-folded
    # sort - while genuinely different names ("... unity" vs "... unity group")
    # stay separate.
    representatives: dict[str, str] = {}
    for name in sorted(
        {n.strip() for n in (*profile_names, *linked_names) if n and n.strip()},
        key=lambda n: (n.casefold(), n),
    ):
        representatives.setdefault(name.casefold(), name)
    names = sorted(representatives.values(), key=str.casefold)
    return ok("Social groups fetched successfully", names)


@router.get("/{member_id}", dependencies=[READ])
async def get_member(member_id: UUID, db: DBSession, current_user: CurrentUser):
    member = await _get_member(db, member_id)
    if member is None:
        raise NotFoundException("Member", str(member_id))
    scope = await get_access_scope(db, current_user)
    if not scope.unrestricted:
        # A member outside the caller's group must look like a missing record, not
        # a forbidden one: a 403 would confirm the id exists.
        if scope.member_id is not None and member.id == scope.member_id:
            pass
        elif current_user.id is not None and member.user_id == current_user.id:
            pass
        elif scope.group_id is None or not await member_in_group(
            db, member, scope.group_id
        ):
            raise NotFoundException("Member", str(member_id))
    # The profile fields are part of the member record the panel renders, so a
    # single fetch answers with the same shape as a list item.
    return ok(
        "Member fetched successfully",
        _member_list_item(
            member, ProfileService(db), include_inactive=scope.unrestricted
        ),
    )


@router.patch("/{member_id}", dependencies=[UPDATE])
async def update_member(
    member_id: UUID, body: MemberUpdate, current_user: CurrentUser, db: DBSession
):
    repo = MemberRepository(db)
    member = await repo.get_by_id(member_id)
    if member is None:
        raise NotFoundException("Member", str(member_id))
    await assert_member_access(db, current_user, member)
    columns = body.member_columns()
    columns.pop("group_id", None)
    group_selection_sent = bool(
        {"group_id", "group_ids"} & body.model_fields_set
    )
    requested_group_ids = body.requested_group_ids()
    scope = await get_admin_scope(db, current_user)
    if group_selection_sent and not requested_group_ids:
        raise BadRequestException("A member must belong to at least one group")

    # If a new password is provided, validate and hash it; if empty/omitted, leave unchanged
    new_password_hash: str | None = None
    if body.password is not None and body.password.strip():
        validate_password(body.password.strip())
        new_password_hash = hash_password(body.password.strip())

    # Keep member login phone number updated when edited
    sent_phone = (
        body.phone_number
        if "phone_number" in body.model_fields_set
        else (body.contact_phone if "contact_phone" in body.model_fields_set else None)
    )
    norm_phone = normalize_phone_number(sent_phone.strip()) if sent_phone and sent_phone.strip() else None
    if norm_phone:
        columns["contact_phone"] = norm_phone

    sent_email = (
        (body.contact_email or getattr(body, "email", None) or "").strip().lower()
        if ("contact_email" in body.model_fields_set or "email" in body.model_fields_set)
        else None
    )
    sent_name = body.full_name.strip() if "full_name" in body.model_fields_set and body.full_name else None

    if norm_phone or sent_email:
        await purge_soft_deleted_conflicts(
            db,
            phones=[norm_phone] if norm_phone else (),
            emails=[sent_email] if sent_email else (),
        )

    if member.user_id is not None:
        user = await db.get(User, member.user_id)
        if user:
            if norm_phone and user.phone_number != norm_phone:
                phone_owner = await UserRepository(db).get_by_phone(norm_phone)
                if phone_owner and phone_owner.id != user.id:
                    raise AlreadyExistsException("This phone number is already registered.")
                user.phone_number = norm_phone
            if sent_email and user.email != sent_email:
                email_owner = await UserRepository(db).get_by_email(sent_email)
                if email_owner and email_owner.id != user.id:
                    raise AlreadyExistsException("This email is already registered.")
                user.email = sent_email
            if sent_name:
                user.full_name = sent_name
            if new_password_hash:
                user.password_hash = new_password_hash
                await AuditService(db).log(
                    AuditAction.PASSWORD_CHANGE,
                    user_id=current_user.id,
                    entity_type="user",
                    entity_id=user.id,
                    details={"reset_by": str(current_user.id), "source": "member_update"},
                )
    else:
        phone_candidate = (
            norm_phone
            or (normalize_phone_number(member.contact_phone) if member.contact_phone else None)
            or (
                normalize_phone_number(member.profile_data.get("phone_number"))
                if (member.profile_data or {}).get("phone_number")
                else None
            )
        )
        if phone_candidate:
            user_repo = UserRepository(db)
            user = await user_repo.get_by_phone(phone_candidate)
            if user is None and sent_email:
                user = await user_repo.get_by_email(sent_email)
            if user:
                if new_password_hash:
                    user.password_hash = new_password_hash
                if norm_phone and user.phone_number != norm_phone:
                    user.phone_number = norm_phone
                if sent_email and user.email != sent_email:
                    user.email = sent_email
                member.user_id = user.id
            elif new_password_hash:
                role_res = await db.execute(
                    select(Role).where(Role.name == RoleName.MEMBER.value)
                )
                member_role = role_res.scalar_one_or_none()
                user = await user_repo.create(
                    email=sent_email or member.contact_email or (member.profile_data or {}).get("email"),
                    full_name=sent_name or getattr(member, "full_name", None) or f"{member.first_name} {member.last_name}".strip() or "Member",
                    phone_number=phone_candidate,
                    password_hash=new_password_hash,
                    is_active=True,
                    role_id=member_role.id if member_role else None,
                )
                member.user_id = user.id

    member = await repo.update(member, **columns)
    if group_selection_sent:
        await memberships.sync_memberships(
            db,
            member,
            requested_group_ids,
            managed_group_id=scope,
        )
    # Profile fields live in ``members.profile_data``; a Group Admin has no access to
    # ``PUT /profile`` (that writes the caller's own profile), so the admin edit path
    # must write them too or the panel could never maintain a full member profile.
    await ProfileService(db).apply_values(member, body.profile_values())
    # The panel edits a name through the first/middle/last columns, while the
    # directory displays the profile ``full_name``. Keep them in step, or a
    # rename would silently not show up - unless the caller sent full_name
    # itself, which is then the value that wins.
    if {"first_name", "middle_name", "last_name"} & set(
        columns
    ) and "full_name" not in body.model_fields_set:
        derived_name = " ".join(
            part
            for part in (member.first_name, member.middle_name, member.last_name)
            if part
        ).strip()
        if derived_name:
            profile_data = dict(member.profile_data or {})
            profile_data["full_name"] = derived_name
            member.profile_data = profile_data
    required_fields = ["first_name", "last_name", "contact_email"]
    member.is_profile_complete = all(getattr(member, f) for f in required_fields)
    await AuditService(db).log(
        AuditAction.MEMBER_UPDATE, entity_type="member", entity_id=member.id
    )
    await db.flush()
    await invalidate_member_cache()
    if group_selection_sent or "group_designation" in body.model_fields_set:
        await invalidate_group_cache()
    # `updated_at` is a server-side onupdate column, so it is expired after the
    # flush and reading it would trigger lazy IO outside the async context -
    # reload before serializing.
    member = await _reload_member(db, member.id)
    profiles = ProfileService(db)
    return ok(
        "Member updated successfully",
        _member_list_item(member, profiles),
    )


@router.post("/{member_id}/photo/{role}", dependencies=[UPDATE])
async def upload_member_photo(
    member_id: UUID,
    role: str,
    request: Request,
    db: DBSession,
    current_user: CurrentUser,
    photo: UploadFile | None = File(default=None),
    file: UploadFile | None = File(default=None),
):
    """Upload or replace the member's (``role=member``) or their spouse's
    (``role=spouse``) photo.

    The bytes go to object storage; only the URL and the object key are stored
    in Postgres. Replacing a photo uploads the new object first, so a storage
    failure leaves the previous photo in place. The file is accepted as either
    ``photo`` or ``file``, matching the two field names the API already uses.
    """
    upload = photo or file
    if upload is None:
        raise BadRequestException("A photo file is required", "INVALID_PHOTO")
    if role not in SLOTS:
        raise BadRequestException(
            f"Unknown photo slot '{role}'; use 'member' or 'spouse'",
            "INVALID_PHOTO",
        )
    member = await _get_member(db, member_id)
    if member is None:
        raise NotFoundException("Member", str(member_id))
    await assert_member_access(db, current_user, member)

    ip_address = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")
    # One byte past the limit is enough to detect an oversized upload without
    # buffering an arbitrarily large file into memory first.
    content = await upload.read(MAX_IMAGE_SIZE + 1)
    url = await MemberPhotoService(db).upload(
        member,
        role=role,
        file_name=upload.filename,
        content=content,
        mime_type=upload.content_type,
        uploaded_by=current_user.id,
        ip_address=ip_address,
        user_agent=user_agent,
        base_url=str(request.base_url),
    )
    await AuditService(db).log(
        AuditAction.MEMBER_UPDATE,
        user_id=current_user.id,
        entity_type="member",
        entity_id=member.id,
        details={"field": f"{role}_photo", "photo_url": url},
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await db.flush()
    await invalidate_member_cache()
    # `updated_at` is server-side, so the row is expired by the flush above and
    # must be reloaded before it is serialized.
    member = await _reload_member(db, member.id)
    return _photo_response(
        "Member photo uploaded successfully",
        url,
        role=role,
        member=_member_list_item(member, ProfileService(db)),
    )


@router.delete("/{member_id}/photo/{role}", dependencies=[UPDATE])
async def delete_member_photo(
    member_id: UUID,
    role: str,
    request: Request,
    db: DBSession,
    current_user: CurrentUser,
):
    """Remove one photo: clear its URL from the member, then delete the stored
    object and its media row (best effort - storage trouble is logged, not
    turned into a failed request)."""
    if role not in SLOTS:
        raise BadRequestException(
            f"Unknown photo slot '{role}'; use 'member' or 'spouse'",
            "INVALID_PHOTO",
        )
    member = await _get_member(db, member_id)
    if member is None:
        raise NotFoundException("Member", str(member_id))
    await assert_member_access(db, current_user, member)

    ip_address = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")
    await MemberPhotoService(db).remove(member, role=role)
    await AuditService(db).log(
        AuditAction.MEMBER_UPDATE,
        user_id=current_user.id,
        entity_type="member",
        entity_id=member.id,
        details={"field": f"{role}_photo", "photo_url": None},
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await db.flush()
    await invalidate_member_cache()
    return _photo_response("Member photo deleted successfully", None, role=role)


@router.post("/{member_id}/approve")
async def approve_member(
    member_id: UUID,
    body: MemberApproveRequest,
    db: DBSession,
    current_user=APPROVE,
):
    repo = MemberRepository(db)
    member = await repo.get_by_id(member_id)
    if member is None:
        raise NotFoundException("Member", str(member_id))

    is_guest = (
        (member.profile_data or {}).get("tag") == "GUEST"
        or (member.profile_data or {}).get("role") == "GUEST"
    )
    if not is_guest and member.user_id:
        user_row = await db.get(User, member.user_id)
        if (
            user_row
            and user_row.role
            and resolve_role_name(user_row.role.name) == RoleName.GUEST
        ):
            is_guest = True

    if is_guest:
        caller_role = (
            resolve_role_name(current_user.role.name) if current_user.role else None
        )
        if caller_role is not RoleName.SUPER_ADMIN:
            raise ForbiddenException("Only Super Admin can approve Guest registrations.")
    else:
        await assert_member_access(db, current_user, member)

    if body.status == MemberStatus.REJECTED:
        member = await _reload_member(db, member.id)
        member.membership_status = MemberStatus.REJECTED.value
        member.rejection_reason = body.rejection_reason
        if member.user is not None:
            member.user.is_active = False
        snapshot = _member_out(member)

        await AuditService(db).log(
            AuditAction.MEMBER_REJECT,
            user_id=current_user.id,
            entity_type="member",
            entity_id=member.id,
            details={"reason": body.rejection_reason, "deleted": True},
        )
        await hard_delete_rejected_account(
            db,
            member=member,
            user=member.user,
            actor_user_id=current_user.id,
        )
        await invalidate_member_cache()
        await invalidate_group_cache()
        return ok("Member rejected and deleted successfully", snapshot)

    if body.status in (
        MemberStatus.APPROVED,
        MemberStatus.BLOCKED,
    ):
        member.membership_status = body.status.value
        if body.status == MemberStatus.APPROVED:
            member.approved_at = datetime.now(UTC)
            member.joined_at = member.joined_at or datetime.now(UTC)
            member.approved_by = current_user.id
            member.rejection_reason = None
            if member.user_id is not None:
                linked_user = await db.get(User, member.user_id)
                if linked_user is not None:
                    linked_user.is_active = True
            if not member.membership_number and member.group_id:
                group = await db.get(SocialGroup, member.group_id)
                if group and group.group_id:
                    await assign_member_id(db, member, group)
        else:
            member.rejection_reason = body.rejection_reason
            if member.user_id is not None:
                linked_user = await db.get(User, member.user_id)
                if linked_user is not None:
                    linked_user.is_active = False
        action = (
            AuditAction.MEMBER_APPROVE
            if body.status == MemberStatus.APPROVED
            else AuditAction.MEMBER_BLOCK
        )
        await AuditService(db).log(
            action, user_id=current_user.id, entity_type="member", entity_id=member.id
        )
        await db.flush()
    else:
        raise BadRequestException("Use update endpoint for status changes")
    await invalidate_member_cache()
    await invalidate_group_cache()
    member = await _reload_member(db, member.id)
    return ok("Member status updated successfully", _member_out(member))


@router.delete("/{member_id}", dependencies=[DELETE])
async def delete_member(member_id: UUID, current_user: CurrentUser, db: DBSession):
    repo = MemberRepository(db)
    member = await repo.get_by_id(member_id)
    if member is None:
        raise NotFoundException("Member", str(member_id))
    await assert_member_access(db, current_user, member)

    member = await _reload_member(db, member.id)
    linked_user = member.user or (
        await db.get(User, member.user_id) if member.user_id is not None else None
    )
    await AuditService(db).log(
        AuditAction.MEMBER_DELETE,
        user_id=current_user.id,
        entity_type="member",
        entity_id=member.id,
        details={
            "hard_delete": True,
            "user_id": str(member.user_id) if member.user_id else None,
        },
    )
    await hard_delete_account(
        db,
        member=member,
        user=linked_user,
        actor_user_id=current_user.id,
        protect_actor=False,
        delete_member_record=True,
    )
    await invalidate_member_cache()
    await invalidate_group_cache()
    return ok("Member deleted successfully")
