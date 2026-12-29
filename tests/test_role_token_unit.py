from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.core.constants import RoleName
from app.core.exceptions import UnauthorizedException
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_access_token,
    decode_refresh_token,
)
from app.dependencies import get_current_user, get_optional_user
from app.models.user import RefreshToken, Role, User
from app.repositories.user_repository import UserRepository
from app.services.auth_service import AuthService
from app.utils.helpers import hash_refresh_token


def _make_user(
    *,
    role_name: str = RoleName.MEMBER.value,
    token_version: int = 1,
    is_active: bool = True,
    is_deleted: bool = False,
    group_id: uuid.UUID | None = None,
) -> User:
    role = Role(id=uuid.uuid4(), name=role_name, description=role_name)
    return User(
        id=uuid.uuid4(),
        full_name="Test User",
        phone_number="+919876543210",
        password_hash="hash",
        is_active=is_active,
        is_deleted=is_deleted,
        role_id=role.id,
        role=role,
        group_id=group_id,
        token_version=token_version,
    )


def test_tokens_embed_token_version_claim():
    access = create_access_token(subject="user-1", token_version=3)
    refresh = create_refresh_token(subject="user-1", token_version=3)

    assert decode_access_token(access)["tv"] == 3
    assert decode_refresh_token(refresh)["tv"] == 3


@pytest.mark.asyncio
async def test_get_current_user_rejects_stale_token_version():
    user = _make_user(token_version=2)
    stale_token = create_access_token(subject=str(user.id), token_version=1)
    valid_token = create_access_token(subject=str(user.id), token_version=2)

    db = AsyncMock()
    with (
        patch("app.dependencies.UserRepository") as repo_cls,
        patch("app.dependencies.assert_user_group_access", new=AsyncMock()),
    ):
        repo_cls.return_value.get_by_id = AsyncMock(return_value=user)

        # Matching token_version succeeds
        resolved = await get_current_user(db=db, credentials=valid_token)
        assert resolved is user
        assert await get_optional_user(db=db, credentials=valid_token) is user

        # Stale token_version returns 401 (and None for optional user)
        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(db=db, credentials=stale_token)
        assert exc_info.value.status_code == 401
        assert await get_optional_user(db=db, credentials=stale_token) is None

        # Tampered boolean tv=True is rejected
        bool_tv_token = create_access_token(
            subject=str(user.id), extra_claims={"tv": True}
        )
        with pytest.raises(HTTPException) as bool_exc:
            await get_current_user(db=db, credentials=bool_tv_token)
        assert bool_exc.value.status_code == 401


@pytest.mark.asyncio
async def test_refresh_rejects_revoked_or_version_mismatched_token():
    user = _make_user(role_name=RoleName.GROUP_ADMIN.value, token_version=2)
    old_refresh = create_refresh_token(subject=str(user.id), token_version=1)
    valid_refresh = create_refresh_token(subject=str(user.id), token_version=2)

    session = AsyncMock()
    service = AuthService(session)
    service.users = MagicMock()
    service.users.get_by_id = AsyncMock(return_value=user)
    service.users.create_refresh_token = AsyncMock()

    # Case 1: RefreshToken row marked revoked -> 401
    revoked_row = RefreshToken(
        user_id=user.id,
        token_hash=hash_refresh_token(old_refresh),
        expires_at=datetime.now(UTC) + timedelta(days=1),
        revoked_at=datetime.now(UTC),
    )
    session.execute = AsyncMock(
        return_value=SimpleNamespace(scalar_one_or_none=lambda: revoked_row)
    )
    with pytest.raises(UnauthorizedException) as exc_revoked:
        await service.refresh(refresh_token=old_refresh)
    assert exc_revoked.value.status_code == 401

    # Case 2: Even if DB row weren't revoked, mismatched token_version -> 401
    unrevoked_old_row = RefreshToken(
        user_id=user.id,
        token_hash=hash_refresh_token(old_refresh),
        expires_at=datetime.now(UTC) + timedelta(days=1),
        revoked_at=None,
    )
    session.execute = AsyncMock(
        return_value=SimpleNamespace(scalar_one_or_none=lambda: unrevoked_old_row)
    )
    with pytest.raises(UnauthorizedException) as exc_tv:
        await service.refresh(refresh_token=old_refresh)
    assert exc_tv.value.status_code == 401

    # Case 3: Matching token_version succeeds and returns latest role from DB
    valid_row = RefreshToken(
        user_id=user.id,
        token_hash=hash_refresh_token(valid_refresh),
        expires_at=datetime.now(UTC) + timedelta(days=1),
        revoked_at=None,
    )
    session.execute = AsyncMock(
        return_value=SimpleNamespace(scalar_one_or_none=lambda: valid_row)
    )
    with patch(
        "app.services.auth_service.assert_user_group_access", new=AsyncMock()
    ):
        refreshed = await service.refresh(refresh_token=valid_refresh)
    assert refreshed["user"].role.name == RoleName.GROUP_ADMIN.value
    assert decode_access_token(refreshed["tokens"]["access_token"])["tv"] == 2
    assert decode_refresh_token(refreshed["tokens"]["refresh_token"])["tv"] == 2


@pytest.mark.asyncio
async def test_revoke_all_user_tokens_increments_version_and_revokes_db_tokens():
    user = _make_user(token_version=1)
    session = AsyncMock()
    repo = UserRepository(session)

    await repo.revoke_all_user_tokens(user)

    assert user.token_version == 2
    session.execute.assert_awaited_once()
    session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_revoke_all_tokens_for_user_ids_noops_on_empty_list():
    session = AsyncMock()
    repo = UserRepository(session)

    await repo.revoke_all_tokens_for_user_ids([])
    session.execute.assert_not_awaited()

    await repo.revoke_all_tokens_for_user_ids([uuid.uuid4()])
    assert session.execute.await_count == 2
    session.flush.assert_awaited_once()
