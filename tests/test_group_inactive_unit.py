from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.api.v1.groups import _sync_group_active_fields, get_group, update_group
from app.core.constants import MemberStatus, RoleName
from app.core.exceptions import BadRequestException, ForbiddenException, NotFoundException
from app.core.scope import get_access_scope, member_group_ids
from app.core.security import create_access_token, create_refresh_token
from app.dependencies import get_current_user, get_optional_user
from app.models.group import SocialGroup
from app.models.member import Member
from app.models.member_group import MemberGroupMembership
from app.models.user import RefreshToken, Role, User
from app.repositories.group_repository import GroupRepository
from app.schemas.group import SocialGroupUpdate
from app.services.auth_service import AuthService
from app.services.group_status_service import (
    assert_user_group_access,
    get_user_group_status,
    is_group_active,
    resolve_user_out,
    revoke_tokens_for_deactivated_group,
)
from app.services.profile_service import ProfileService
from app.utils.helpers import hash_refresh_token


def _compile_pg(stmt) -> str:
    return str(
        stmt.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


def _make_group(
    name: str,
    *,
    is_active: bool = True,
    status: str = "ACTIVE",
    is_deleted: bool = False,
    code: str | None = None,
) -> SocialGroup:
    return SocialGroup(
        id=uuid.uuid4(),
        name=name,
        group_id=code,
        status=status,
        is_active=is_active,
        is_deleted=is_deleted,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


def _make_user(
    *,
    role_name: str = RoleName.MEMBER.value,
    group: SocialGroup | None = None,
    group_id: uuid.UUID | None = None,
    is_active: bool = True,
    token_version: int = 1,
) -> User:
    role = Role(id=uuid.uuid4(), name=role_name, description=role_name)
    resolved_gid = group.id if group is not None else group_id
    return User(
        id=uuid.uuid4(),
        full_name="Test User",
        phone_number="+919876543210",
        password_hash="hash",
        is_active=is_active,
        is_email_verified=False,
        is_phone_verified=True,
        is_deleted=False,
        role_id=role.id,
        role=role,
        group_id=resolved_gid,
        group=group,
        token_version=token_version,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


def _scalar_result(value):
    return SimpleNamespace(
        scalar_one_or_none=lambda: value,
        scalars=lambda: SimpleNamespace(
            all=lambda: [] if value is None else [value],
            first=lambda: value,
        ),
    )


def _list_result(values: list):
    return SimpleNamespace(
        scalar_one_or_none=lambda: values[0] if values else None,
        scalars=lambda: SimpleNamespace(
            all=lambda: values,
            first=lambda: values[0] if values else None,
        ),
    )


def test_is_group_active_and_sync_fields():
    active = _make_group("Active", is_active=True, status="ACTIVE")
    inactive_flag = _make_group("Flag", is_active=False, status="ACTIVE")
    inactive_status = _make_group("Status", is_active=True, status="INACTIVE")
    deleted = _make_group("Deleted", is_active=True, status="ACTIVE", is_deleted=True)

    assert is_group_active(active) is True
    assert is_group_active(inactive_flag) is False
    assert is_group_active(inactive_status) is False
    assert is_group_active(deleted) is False
    assert is_group_active(None) is False

    payload_flag = {"is_active": False}
    _sync_group_active_fields(payload_flag)
    assert payload_flag == {"is_active": False, "status": "INACTIVE"}

    payload_status = {"status": " inactive "}
    _sync_group_active_fields(payload_status)
    assert payload_status == {"status": "INACTIVE", "is_active": False}

    payload_reactivate = {"is_active": True}
    _sync_group_active_fields(payload_reactivate)
    assert payload_reactivate == {"is_active": True, "status": "ACTIVE"}

    with pytest.raises(BadRequestException):
        _sync_group_active_fields({"status": "   "})


@pytest.mark.asyncio
async def test_member_blocked_when_all_groups_inactive():
    group_a = _make_group("Group A", is_active=False, status="INACTIVE")
    user = _make_user(role_name=RoleName.MEMBER.value, group=group_a)
    member = Member(
        id=uuid.uuid4(),
        user_id=user.id,
        group_id=group_a.id,
        first_name="A",
        last_name="B",
        membership_status=MemberStatus.APPROVED.value,
    )

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(member),      # _find_member_for_user
            _list_result([group_a.id]),  # MemberGroupMembership.group_id
            _list_result([]),            # GroupMember.group_id
            _list_result([group_a]),     # SocialGroup rows
        ]
    )

    with pytest.raises(ForbiddenException) as exc_info:
        await assert_user_group_access(db, user)
    assert "inactive" in exc_info.value.detail.lower()


@pytest.mark.asyncio
async def test_multigroup_member_allowed_with_group_b_fallback_when_primary_inactive():
    group_a = _make_group("Group A", is_active=False, status="INACTIVE", code="MP09001")
    group_b = _make_group("Group B", is_active=True, status="ACTIVE", code="MP09002")
    user = _make_user(role_name=RoleName.MEMBER.value, group=group_a)
    member = Member(
        id=uuid.uuid4(),
        user_id=user.id,
        group_id=group_a.id,
        first_name="A",
        last_name="B",
        membership_status=MemberStatus.APPROVED.value,
    )

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(member),                  # _find_member_for_user
            _list_result([group_a.id, group_b.id]),  # MemberGroupMembership (priority 1, 2)
            _list_result([]),                        # GroupMember
            _list_result([group_a, group_b]),        # SocialGroup rows
        ]
    )

    status = await assert_user_group_access(db, user)
    assert status.has_any_groups is True
    assert status.active_groups == [group_b]
    assert status.effective_primary is group_b

    # resolve_user_out uses cached status and swaps UserOut.group_id/group_name to Group B
    user_out = await resolve_user_out(db, user)
    assert user_out.group_id == group_b.id
    assert user_out.group_name == "Group B"

    # get_access_scope resolves Member's scope.group_id to Group B as well
    scope_db = AsyncMock()
    scope_db.execute = AsyncMock(return_value=_scalar_result(member))
    scope = await get_access_scope(scope_db, user)
    assert scope.group_id == group_b.id


@pytest.mark.asyncio
async def test_group_admin_blocked_when_administered_group_inactive():
    group_a = _make_group("Group A", is_active=False, status="INACTIVE")
    admin_user = _make_user(role_name=RoleName.GROUP_ADMIN.value, group=group_a)

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_scalar_result(group_a))

    with pytest.raises(ForbiddenException):
        await assert_user_group_access(db, admin_user)


@pytest.mark.asyncio
async def test_super_admin_and_guest_exempt_from_group_inactive_block():
    inactive_group = _make_group("Group A", is_active=False, status="INACTIVE")
    super_admin = _make_user(role_name=RoleName.SUPER_ADMIN.value, group=inactive_group)
    guest = _make_user(role_name=RoleName.GUEST.value)

    db = AsyncMock()
    sa_status = await assert_user_group_access(db, super_admin)
    guest_status = await assert_user_group_access(db, guest)

    assert sa_status.has_any_groups is False
    assert guest_status.has_any_groups is False
    db.execute.assert_not_awaited()


def test_profile_service_hides_inactive_primary_and_promotes_active_secondary_in_view():
    group_a = _make_group("Group A", is_active=False, status="INACTIVE", code="MP09001")
    group_b = _make_group("Group B", is_active=True, status="ACTIVE", code="MP09002")

    user = _make_user(role_name=RoleName.MEMBER.value, group=group_a)
    m1 = MemberGroupMembership(
        id=uuid.uuid4(),
        group_id=group_a.id,
        priority=1,
        membership_number="MP09001001",
        group=group_a,
    )
    m2 = MemberGroupMembership(
        id=uuid.uuid4(),
        group_id=group_b.id,
        priority=2,
        membership_number="MP09002007",
        group=group_b,
    )
    member = Member(
        id=uuid.uuid4(),
        user_id=user.id,
        group_id=group_a.id,
        group=group_a,
        user=user,
        first_name="Raj",
        last_name="Jain",
        membership_number="MP09001001",
        membership_status=MemberStatus.APPROVED.value,
        profile_data={
            "full_name": "Raj Jain",
            "social_group_name": "Group A",
            "social_group_association_name": "Group A",
        },
        group_memberships=[m1, m2],
        family_members=[],
        professional_info=[],
    )

    service = ProfileService(AsyncMock())

    # App/Member view (include_inactive=False): only Group B is visible, marked primary for UI
    profile = service.build_profile(member, include_inactive=False)
    assert profile.group_id == str(group_b.id)
    assert profile.group_name == "Group B"
    assert profile.social_group_name == "Group B"
    assert profile.social_group_association_name == "Group B"
    assert profile.membership_number == "MP09002007"
    assert len(profile.groups) == 1
    assert profile.groups[0].group_id == str(group_b.id)
    assert profile.groups[0].is_primary is True
    assert len(profile.group_memberships) == 1
    assert profile.group_memberships[0].group_id == group_b.id
    assert profile.group_memberships[0].is_primary is True
    assert profile.group_memberships[0].priority == 2

    # Admin view (include_inactive=True): both Group A and Group B remain visible
    admin_profile = service.build_profile(member, include_inactive=True)
    assert admin_profile.group_id == str(group_a.id)
    assert len(admin_profile.groups) == 2
    assert admin_profile.groups[0].is_primary is True
    assert admin_profile.groups[1].is_primary is False


@pytest.mark.asyncio
async def test_revoke_tokens_only_revokes_users_without_remaining_active_group():
    group_a = _make_group("Group A", is_active=False, status="INACTIVE")
    group_b = _make_group("Group B", is_active=True, status="ACTIVE")

    single_member = _make_user(role_name=RoleName.MEMBER.value, group=group_a)
    multi_member = _make_user(role_name=RoleName.MEMBER.value, group=group_a)
    group_admin = _make_user(role_name=RoleName.GROUP_ADMIN.value, group=group_a)
    super_admin = _make_user(role_name=RoleName.SUPER_ADMIN.value, group=group_a)

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _list_result([single_member.id, multi_member.id, group_admin.id, super_admin.id]),
            _list_result([]),
            _list_result([]),
            _list_result([single_member, multi_member, group_admin, super_admin]),
        ]
    )

    async def fake_status(_db, candidate: User, *, use_cache: bool = True):
        if candidate.id == single_member.id:
            return SimpleNamespace(
                administered_group_inactive=False,
                has_any_groups=True,
                active_groups=[],
            )
        if candidate.id == multi_member.id:
            return SimpleNamespace(
                administered_group_inactive=False,
                has_any_groups=True,
                active_groups=[group_b],
            )
        return SimpleNamespace(
            administered_group_inactive=True,
            has_any_groups=True,
            active_groups=[],
        )

    with (
        patch("app.services.group_status_service.get_user_group_status", side_effect=fake_status),
        patch("app.services.group_status_service.UserRepository") as user_repo_cls,
    ):
        user_repo_cls.return_value.revoke_all_tokens_for_user_ids = AsyncMock()
        revoked = await revoke_tokens_for_deactivated_group(db, group_a.id)

    assert set(revoked) == {single_member.id, group_admin.id}
    user_repo_cls.return_value.revoke_all_tokens_for_user_ids.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_group_deactivation_revokes_tokens_and_invalidates_caches():
    group = _make_group("Group A", is_active=True, status="ACTIVE")
    admin_user = _make_user(role_name=RoleName.SUPER_ADMIN.value)
    db = AsyncMock()

    with (
        patch("app.api.v1.groups.GroupRepository") as repo_cls,
        patch("app.api.v1.groups.assert_group_access", new=AsyncMock()),
        patch(
            "app.api.v1.groups.revoke_tokens_for_deactivated_group",
            new=AsyncMock(return_value=[uuid.uuid4()]),
        ) as revoke_mock,
        patch("app.api.v1.groups.AuditService") as audit_cls,
        patch("app.api.v1.groups.invalidate_group_cache", new=AsyncMock()) as inv_grp,
        patch("app.api.v1.groups.invalidate_member_cache", new=AsyncMock()) as inv_mem,
    ):
        deactivated_group = _make_group("Group A", is_active=False, status="INACTIVE")
        deactivated_group.id = group.id
        repo_cls.return_value.get_by_id = AsyncMock(return_value=group)
        repo_cls.return_value.update = AsyncMock(return_value=deactivated_group)
        audit_cls.return_value.log = AsyncMock()

        resp = await update_group(
            group_id=group.id,
            body=SocialGroupUpdate(is_active=False),
            current_user=admin_user,
            db=db,
        )

    assert resp["success"] is True
    assert resp["data"].is_active is False
    assert resp["data"].status == "INACTIVE"
    revoke_mock.assert_awaited_once_with(db, group.id)
    inv_grp.assert_awaited_once()
    inv_mem.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_group_hides_inactive_group_from_non_super_admin():
    inactive_group = _make_group("Hidden Group", is_active=False, status="INACTIVE")
    member_user = _make_user(role_name=RoleName.MEMBER.value, group=inactive_group)
    super_admin = _make_user(role_name=RoleName.SUPER_ADMIN.value)

    db = AsyncMock()
    with (
        patch("app.api.v1.groups.GroupRepository") as repo_cls,
        patch(
            "app.api.v1.groups.get_access_scope",
            new=AsyncMock(return_value=SimpleNamespace(unrestricted=False, group_id=inactive_group.id)),
        ),
    ):
        repo_cls.return_value.get_by_id = AsyncMock(return_value=inactive_group)
        with pytest.raises(NotFoundException):
            await get_group(inactive_group.id, db, member_user)

    with (
        patch("app.api.v1.groups.GroupRepository") as repo_cls,
        patch(
            "app.api.v1.groups.get_access_scope",
            new=AsyncMock(return_value=SimpleNamespace(unrestricted=True, group_id=None)),
        ),
    ):
        repo_cls.return_value.get_by_id = AsyncMock(return_value=inactive_group)
        repo_cls.return_value.get_member_counts = AsyncMock(return_value={inactive_group.id: 3})
        repo_cls.return_value.get_post_holder_counts = AsyncMock(return_value={inactive_group.id: 1})
        res = await get_group(inactive_group.id, db, super_admin)
        assert res["data"].id == inactive_group.id
        assert res["data"].is_active is False


@pytest.mark.asyncio
async def test_get_current_user_and_refresh_block_inactive_group_session():
    user = _make_user(role_name=RoleName.MEMBER.value, token_version=1)
    access_token = create_access_token(subject=str(user.id), token_version=1)
    refresh_token = create_refresh_token(subject=str(user.id), token_version=1)

    db = AsyncMock()
    with (
        patch("app.dependencies.UserRepository") as repo_cls,
        patch(
            "app.dependencies.assert_user_group_access",
            side_effect=ForbiddenException("Your group is currently inactive."),
        ),
    ):
        repo_cls.return_value.get_by_id = AsyncMock(return_value=user)
        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(db=db, credentials=access_token)
        assert exc_info.value.status_code == 403
        assert await get_optional_user(db=db, credentials=access_token) is None

    session = AsyncMock()
    valid_row = RefreshToken(
        user_id=user.id,
        token_hash=hash_refresh_token(refresh_token),
        expires_at=datetime.now(UTC) + timedelta(days=1),
        revoked_at=None,
    )
    session.execute = AsyncMock(return_value=_scalar_result(valid_row))
    service = AuthService(session)
    service.users = MagicMock()
    service.users.get_by_id = AsyncMock(return_value=user)

    with patch(
        "app.services.auth_service.assert_user_group_access",
        side_effect=ForbiddenException("Your group is currently inactive."),
    ):
        with pytest.raises(ForbiddenException):
            await service.refresh(refresh_token=refresh_token)


@pytest.mark.asyncio
async def test_repository_and_member_group_ids_compile_active_group_filters():
    session = AsyncMock()
    mock_count = MagicMock()
    mock_count.scalar_one.return_value = 0
    mock_rows = MagicMock()
    mock_rows.all.return_value = []
    session.execute = AsyncMock(side_effect=[mock_count, mock_rows])

    await GroupRepository(session).search_detailed(None, active_only=True)
    sql = _compile_pg(session.execute.call_args_list[0].args[0])
    assert "social_groups.is_active IS true" in sql
    assert "upper(trim(social_groups.status)) = 'ACTIVE'" in sql

    mgm_session = AsyncMock()
    mgm_session.execute = AsyncMock(return_value=_list_result([]))
    await member_group_ids(mgm_session, uuid.uuid4(), active_only=True)
    mgm_sql = _compile_pg(mgm_session.execute.call_args.args[0])
    assert "JOIN social_groups ON social_groups.id = member_group_memberships.group_id" in mgm_sql
    assert "social_groups.is_active IS true" in mgm_sql
