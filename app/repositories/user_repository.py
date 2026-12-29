from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import RefreshToken, User
from app.repositories.base_repository import BaseRepository


class UserRepository(BaseRepository[User]):
    model = User

    def __init__(self, session: AsyncSession):
        super().__init__(session)
        self.session = session

    async def get_by_id(self, instance_id: uuid.UUID) -> User | None:
        result = await self.session.execute(
            select(User).where(User.id == instance_id, User.is_deleted.is_(False))
        )
        return result.scalar_one_or_none()

    async def list_all(self, limit: int = 100, offset: int = 0) -> list[User]:
        result = await self.session.execute(
            select(User)
            .where(User.is_deleted.is_(False))
            .order_by(User.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all())

    async def get_by_email(self, email: str) -> User | None:
        result = await self.session.execute(
            select(User).where(User.email == email, User.is_deleted.is_(False))
        )
        return result.scalar_one_or_none()

    async def get_by_phone(self, phone: str) -> User | None:
        result = await self.session.execute(
            select(User).where(User.phone_number == phone, User.is_deleted.is_(False))
        )
        return result.scalar_one_or_none()

    async def get_by_firebase_uid(self, firebase_uid: str) -> User | None:
        result = await self.session.execute(
            select(User).where(
                User.firebase_uid == firebase_uid, User.is_deleted.is_(False)
            )
        )
        return result.scalar_one_or_none()

    async def get_active_by_email(self, email: str) -> User | None:
        result = await self.session.execute(
            select(User).where(
                User.email == email,
                User.is_active.is_(True),
                User.is_deleted.is_(False),
            )
        )
        return result.scalar_one_or_none()

    async def get_active_by_phone(self, phone: str) -> User | None:
        result = await self.session.execute(
            select(User).where(
                User.phone_number == phone,
                User.is_active.is_(True),
                User.is_deleted.is_(False),
            )
        )
        return result.scalar_one_or_none()

    async def assign_role(self, user: User, role_id: uuid.UUID) -> User:
        user.role_id = role_id
        await self.session.flush()
        return user

    async def create_refresh_token(
        self,
        user_id: uuid.UUID,
        token_hash: str,
        expires_at,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> RefreshToken:
        token = RefreshToken(
            user_id=user_id,
            token_hash=token_hash,
            expires_at=expires_at,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        self.session.add(token)
        await self.session.flush()
        return token

    async def revoke_refresh_token(self, token_hash: str) -> None:
        result = await self.session.execute(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash)
        )
        token = result.scalar_one_or_none()
        if token and token.revoked_at is None:
            token.revoked_at = datetime.now(UTC)
            await self.session.flush()

    async def revoke_all_user_tokens(self, user: User) -> None:
        """Invalidate all active access and refresh tokens for a user."""
        user.token_version = (user.token_version or 1) + 1
        await self.session.execute(
            update(RefreshToken)
            .where(
                RefreshToken.user_id == user.id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=datetime.now(UTC))
        )
        await self.session.flush()

    async def revoke_all_tokens_for_user_ids(self, user_ids: list[uuid.UUID]) -> None:
        """Invalidate all active access and refresh tokens for the given user IDs."""
        if not user_ids:
            return
        await self.session.execute(
            update(User)
            .where(User.id.in_(user_ids))
            .values(token_version=User.token_version + 1)
        )
        await self.session.execute(
            update(RefreshToken)
            .where(
                RefreshToken.user_id.in_(user_ids),
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=datetime.now(UTC))
        )
        await self.session.flush()
