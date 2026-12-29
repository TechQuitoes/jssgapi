"""Unit tests for hard-deleting members/guests/users and freeing registration identifiers."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from app.core.constants import RoleName
from app.models.media import Media
from app.models.member import Member
from app.models.user import Role, User
from app.repositories.member_repository import MemberRepository
from app.repositories.user_repository import UserRepository
from app.services import member_deletion_service


class _DummyResult:
    def __init__(self, *, scalar=None, scalars_list=None):
        self._scalar = scalar
        self._scalars_list = scalars_list if scalars_list is not None else []

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return self._scalars_list

    def first(self):
        return self._scalars_list[0] if self._scalars_list else self._scalar


def _compile_sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


@pytest.mark.asyncio
async def test_hard_delete_account_deletes_member_user_media_notifications_and_otps():
    member_id = uuid.uuid4()
    user_id = uuid.uuid4()
    media_id = uuid.uuid4()

    user = User(
        id=user_id,
        phone_number="+919876543210",
        password_hash="x",
        full_name="Test Member",
    )
    member = Member(
        id=member_id,
        user_id=user_id,
        first_name="Test",
        last_name="Member",
        contact_phone="+919876543210",
        profile_data={},
    )
    media = Media(
        id=media_id,
        owner_type="member",
        owner_id=member_id,
        file_name="avatar.png",
        file_type="IMAGE",
        mime_type="image/png",
        file_size=10,
        r2_object_key="members/avatar.png",
        thumb_object_key="members/avatar_thumb.png",
        url="https://cdn.test/members/avatar.png",
    )

    executed_stmts: list[str] = []

    async def _execute(stmt, *args, **kwargs):
        sql = _compile_sql(stmt)
        executed_stmts.append(sql)
        if "FROM media" in sql and "member" in str(stmt.compile().params.values()):
            return _DummyResult(scalars_list=[media])
        return _DummyResult(scalars_list=[])

    db = MagicMock()
    db.execute = AsyncMock(side_effect=_execute)
    db.flush = AsyncMock()
    db.expunge = MagicMock()
    db.sync_session = MagicMock()
    db.sync_session.identity_map = {}

    fake_storage = MagicMock()
    fake_photo_service = MagicMock()
    fake_photo_service.remove_all = AsyncMock()

    with (
        patch.object(
            member_deletion_service, "MemberPhotoService", return_value=fake_photo_service
        ),
        patch.object(
            member_deletion_service.member_photo_service,
            "get_storage",
            return_value=fake_storage,
        ),
        patch.object(member_deletion_service, "_expunge_if_attached"),
    ):
        await member_deletion_service.hard_delete_account(
            db,
            member=member,
            user=user,
            actor_user_id=uuid.uuid4(),
            protect_actor=False,
            delete_member_record=True,
        )

    fake_photo_service.remove_all.assert_awaited_once_with(member)
    fake_storage.delete_object.assert_any_call("members/avatar.png")
    fake_storage.delete_object.assert_any_call("members/avatar_thumb.png")

    joined = "\n".join(executed_stmts)
    assert "DELETE FROM media_objects" in joined
    assert "DELETE FROM media" in joined
    assert "DELETE FROM member_group_memberships" in joined
    assert "DELETE FROM notifications" in joined
    assert "DELETE FROM otp_codes" in joined
    assert "DELETE FROM members" in joined
    assert "DELETE FROM users" in joined


@pytest.mark.asyncio
async def test_hard_delete_account_can_keep_member_when_deleting_only_user():
    user_id = uuid.uuid4()
    user = User(
        id=user_id,
        phone_number="+919876543211",
        password_hash="x",
        full_name="Login Only",
    )

    executed_stmts: list[str] = []

    async def _execute(stmt, *args, **kwargs):
        executed_stmts.append(_compile_sql(stmt))
        return _DummyResult(scalars_list=[])

    db = MagicMock()
    db.execute = AsyncMock(side_effect=_execute)
    db.flush = AsyncMock()
    db.sync_session = MagicMock()
    db.sync_session.identity_map = {}

    with patch.object(member_deletion_service, "_expunge_if_attached"):
        await member_deletion_service.hard_delete_account(
            db,
            user=user,
            delete_member_record=False,
        )

    joined = "\n".join(executed_stmts)
    assert "DELETE FROM users" in joined
    assert "DELETE FROM members" not in joined


@pytest.mark.asyncio
async def test_hard_delete_rejected_account_protects_actor_user():
    actor_id = uuid.uuid4()
    member = Member(
        id=uuid.uuid4(),
        user_id=actor_id,
        first_name="Actor",
        last_name="Admin",
        profile_data={},
    )
    user = User(
        id=actor_id,
        phone_number="+919876543212",
        password_hash="x",
        full_name="Actor Admin",
    )

    executed_stmts: list[str] = []

    async def _execute(stmt, *args, **kwargs):
        executed_stmts.append(_compile_sql(stmt))
        return _DummyResult(scalars_list=[])

    db = MagicMock()
    db.execute = AsyncMock(side_effect=_execute)
    db.flush = AsyncMock()
    db.sync_session = MagicMock()
    db.sync_session.identity_map = {}

    fake_photo_service = MagicMock()
    fake_photo_service.remove_all = AsyncMock()

    with (
        patch.object(
            member_deletion_service, "MemberPhotoService", return_value=fake_photo_service
        ),
        patch.object(member_deletion_service, "_expunge_if_attached"),
    ):
        await member_deletion_service.hard_delete_rejected_account(
            db,
            member=member,
            user=user,
            actor_user_id=actor_id,
        )

    joined = "\n".join(executed_stmts)
    assert "DELETE FROM members" in joined
    assert "DELETE FROM users" not in joined


@pytest.mark.asyncio
async def test_check_phone_in_use_ignores_soft_deleted_users():
    captured_sql: list[str] = []

    async def _execute(stmt, *args, **kwargs):
        captured_sql.append(_compile_sql(stmt))
        return _DummyResult(scalars_list=[])

    db = MagicMock()
    db.execute = AsyncMock(side_effect=_execute)

    repo = MemberRepository(db)
    in_use, source = await repo.check_phone_in_use("+919876543210")
    assert (in_use, source) == (False, None)
    assert len(captured_sql) == 3
    assert "users.is_deleted IS false" in captured_sql[0]
    assert "members.is_deleted IS false" in captured_sql[1]
    assert "members.is_deleted IS false" in captured_sql[2]


@pytest.mark.asyncio
async def test_user_repository_lookups_filter_soft_deleted_users():
    captured_sql: list[str] = []

    async def _execute(stmt, *args, **kwargs):
        captured_sql.append(_compile_sql(stmt))
        return _DummyResult(scalar=None, scalars_list=[])

    db = MagicMock()
    db.execute = AsyncMock(side_effect=_execute)
    repo = UserRepository(db)

    await repo.get_by_id(uuid.uuid4())
    await repo.list_all()
    await repo.get_by_email("user@example.com")
    await repo.get_by_phone("+919876543210")
    await repo.get_by_firebase_uid("uid-123")
    await repo.get_active_by_email("user@example.com")
    await repo.get_active_by_phone("+919876543210")

    assert len(captured_sql) == 7
    for sql in captured_sql:
        assert "users.is_deleted IS false" in sql


@pytest.mark.asyncio
async def test_delete_endpoints_invoke_hard_delete_account():
    from app.api.v1 import guests as guests_api
    from app.api.v1 import members as members_api
    from app.api.v1 import users as users_api

    admin_id = uuid.uuid4()
    admin_user = SimpleNamespace(
        id=admin_id,
        role=SimpleNamespace(name=RoleName.SUPER_ADMIN.value),
    )

    # 1. DELETE /members/{member_id}
    target_user_id = uuid.uuid4()
    target_user = User(
        id=target_user_id,
        phone_number="+919811111111",
        password_hash="x",
        full_name="Del Member",
    )
    target_member = Member(
        id=uuid.uuid4(),
        user_id=target_user_id,
        first_name="Del",
        last_name="Member",
        profile_data={},
    )
    target_member.user = target_user

    db = MagicMock()
    db.get = AsyncMock(return_value=target_user)
    fake_audit = MagicMock()
    fake_audit.log = AsyncMock()
    hard_delete_mock = AsyncMock()

    with (
        patch.object(
            members_api.MemberRepository,
            "get_by_id",
            AsyncMock(return_value=target_member),
        ),
        patch.object(members_api, "assert_member_access", AsyncMock()),
        patch.object(
            members_api, "_reload_member", AsyncMock(return_value=target_member)
        ),
        patch.object(members_api, "AuditService", return_value=fake_audit),
        patch.object(members_api, "hard_delete_account", hard_delete_mock),
        patch.object(members_api, "invalidate_member_cache", AsyncMock()),
        patch.object(members_api, "invalidate_group_cache", AsyncMock()),
    ):
        res = await members_api.delete_member(target_member.id, admin_user, db)

    assert res["success"] is True
    hard_delete_mock.assert_awaited_once()
    assert hard_delete_mock.await_args.kwargs["member"] is target_member
    assert hard_delete_mock.await_args.kwargs["user"] is target_user
    assert hard_delete_mock.await_args.kwargs["protect_actor"] is False
    assert hard_delete_mock.await_args.kwargs["delete_member_record"] is True

    # 2. DELETE /guests/{guest_id}
    guest_user = User(
        id=uuid.uuid4(),
        phone_number="+919822222222",
        password_hash="x",
        full_name="Del Guest",
        is_deleted=False,
    )
    guest_user.role = Role(name=RoleName.GUEST.value)
    db_guest = MagicMock()
    db_guest.get = AsyncMock(return_value=guest_user)
    db_guest.execute = AsyncMock(return_value=_DummyResult(scalar=None))
    hard_delete_guest_mock = AsyncMock()

    with (
        patch.object(guests_api, "AuditService", return_value=fake_audit),
        patch.object(guests_api, "hard_delete_account", hard_delete_guest_mock),
        patch.object(guests_api, "invalidate_member_cache", AsyncMock()),
        patch.object(guests_api, "invalidate_group_cache", AsyncMock()),
    ):
        res_guest = await guests_api.delete_guest(guest_user.id, db_guest, admin_user)

    assert res_guest["success"] is True
    hard_delete_guest_mock.assert_awaited_once()
    assert hard_delete_guest_mock.await_args.kwargs["user"] is guest_user
    assert hard_delete_guest_mock.await_args.kwargs["protect_actor"] is False

    # 3. DELETE /users/{user_id}
    hard_delete_user_mock = AsyncMock()
    with (
        patch.object(
            users_api.UserRepository,
            "get_by_id",
            AsyncMock(return_value=target_user),
        ),
        patch.object(users_api, "AuditService", return_value=fake_audit),
        patch.object(users_api, "hard_delete_account", hard_delete_user_mock),
        patch.object(users_api, "invalidate_member_cache", AsyncMock()),
        patch.object(users_api, "invalidate_group_cache", AsyncMock()),
    ):
        res_user = await users_api.delete_user(target_user.id, db, admin_user)

    assert res_user["success"] is True
    hard_delete_user_mock.assert_awaited_once()
    assert hard_delete_user_mock.await_args.kwargs["user"] is target_user
    assert hard_delete_user_mock.await_args.kwargs["delete_member_record"] is False
