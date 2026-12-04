from __future__ import annotations

from uuid import UUID

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import selectinload

from app.models.federation_post_holder import (
    FederationPostHolder,
    FederationPostHolderMember,
)
from app.repositories.base_repository import BaseRepository
from app.repositories.search_utils import ilike_contains, like_patterns


class FederationPostHolderRepository(BaseRepository[FederationPostHolder]):
    model = FederationPostHolder

    async def get_by_id(self, instance_id: UUID) -> FederationPostHolder | None:
        result = await self.session.execute(
            select(FederationPostHolder)
            .options(selectinload(FederationPostHolder.members))
            .where(
                FederationPostHolder.id == instance_id,
                FederationPostHolder.is_deleted.is_(False),
            )
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _search_condition(search: str):
        _, _, contains, _ = like_patterns(search.strip())
        member_match = FederationPostHolder.id.in_(
            select(FederationPostHolderMember.federation_post_holder_id).where(
                FederationPostHolderMember.is_deleted.is_(False),
                or_(
                    ilike_contains(FederationPostHolderMember.member_name, contains),
                    ilike_contains(FederationPostHolderMember.designation, contains),
                ),
            )
        )
        return or_(
            ilike_contains(FederationPostHolder.name, contains),
            member_match,
        )

    def _filtered_stmt(
        self,
        *,
        search: str | None = None,
        is_active: bool | None = None,
    ) -> Select:
        stmt = select(FederationPostHolder).where(
            FederationPostHolder.is_deleted.is_(False)
        )
        if is_active is not None:
            stmt = stmt.where(FederationPostHolder.is_active.is_(is_active))
        if search and search.strip():
            stmt = stmt.where(self._search_condition(search))
        return stmt

    async def count_filtered(
        self,
        *,
        search: str | None = None,
        is_active: bool | None = None,
    ) -> int:
        stmt = self._filtered_stmt(search=search, is_active=is_active)
        result = await self.session.execute(
            select(func.count()).select_from(stmt.subquery())
        )
        return result.scalar_one()

    async def list_filtered(
        self,
        *,
        search: str | None = None,
        is_active: bool | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[FederationPostHolder]:
        stmt = (
            self._filtered_stmt(search=search, is_active=is_active)
            .options(selectinload(FederationPostHolder.members))
            .order_by(
                FederationPostHolder.sort_order.asc(),
                FederationPostHolder.created_at.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())


class FederationPostHolderMemberRepository(
    BaseRepository[FederationPostHolderMember]
):
    model = FederationPostHolderMember

    async def get_member(
        self, post_holder_id: UUID, member_id: UUID
    ) -> FederationPostHolderMember | None:
        result = await self.session.execute(
            select(FederationPostHolderMember).where(
                FederationPostHolderMember.id == member_id,
                FederationPostHolderMember.federation_post_holder_id == post_holder_id,
                FederationPostHolderMember.is_deleted.is_(False),
            )
        )
        return result.scalar_one_or_none()
