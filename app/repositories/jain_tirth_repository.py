from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import Select, String, case, cast, func, or_, select

from app.core.constants import EventStatus
from app.models.group import SocialGroup
from app.models.jain_tirth import JainTirth
from app.repositories.base_repository import BaseRepository
from app.repositories.search_utils import (
    combine_token_search,
    ilike_contains,
    ilike_exact,
    ilike_prefix,
    ilike_word_prefix,
    like_patterns,
    phone_match_conditions,
)
from app.utils.helpers import is_valid_uuid


class JainTirthRepository(BaseRepository[JainTirth]):
    model = JainTirth

    async def get_by_id(self, instance_id: UUID) -> JainTirth | None:
        result = await self.session.execute(
            select(JainTirth).where(
                JainTirth.id == instance_id,
                JainTirth.is_deleted.is_(False),
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _tirth_term_condition(term: str):
        _, prefix, contains, _ = like_patterns(term)
        group_match = JainTirth.group_id.in_(
            select(SocialGroup.id).where(
                SocialGroup.is_deleted.is_(False),
                or_(
                    ilike_contains(SocialGroup.name, contains),
                    ilike_contains(SocialGroup.city, contains),
                    ilike_contains(SocialGroup.group_id, contains),
                ),
            )
        )
        conds = [
            ilike_contains(JainTirth.title, contains),
            ilike_contains(JainTirth.description, contains),
            ilike_contains(JainTirth.location, contains),
            ilike_contains(JainTirth.city, contains),
            ilike_contains(JainTirth.state, contains),
            ilike_contains(JainTirth.contact_person_name_1, contains),
            *phone_match_conditions(JainTirth.contact_person_phone_1, term),
            ilike_contains(JainTirth.contact_person_name_2, contains),
            *phone_match_conditions(JainTirth.contact_person_phone_2, term),
            ilike_contains(JainTirth.website_url, contains),
            ilike_prefix(cast(JainTirth.id, String), prefix),
            group_match,
        ]
        if is_valid_uuid(term):
            conds.append(JainTirth.id == UUID(term))
        return or_(*conds)

    @classmethod
    def _build_search_expressions(cls, query: str):
        clean_q = query.strip()
        if not clean_q:
            return None, None
        escaped, prefix, contains, word_prefix = like_patterns(clean_q)
        tokens = [t for t in clean_q.split() if t]
        where_cond = combine_token_search(
            cls._tirth_term_condition(clean_q),
            tokens,
            cls._tirth_term_condition,
        )
        rank_expr = case(
            (ilike_exact(JainTirth.title, escaped), 1),
            (ilike_prefix(JainTirth.title, prefix), 2),
            (ilike_word_prefix(JainTirth.title, word_prefix), 3),
            (ilike_prefix(JainTirth.city, prefix), 4),
            (ilike_prefix(JainTirth.state, prefix), 5),
            (ilike_prefix(JainTirth.location, prefix), 5),
            (ilike_contains(JainTirth.title, contains), 6),
            (ilike_contains(JainTirth.city, contains), 7),
            (ilike_contains(JainTirth.state, contains), 8),
            (ilike_contains(JainTirth.location, contains), 9),
            (ilike_contains(JainTirth.contact_person_name_1, contains), 10),
            (ilike_contains(JainTirth.contact_person_name_2, contains), 10),
            else_=20,
        )
        return where_cond, rank_expr

    def _clauses(
        self,
        *,
        group_id: UUID | None,
        ungrouped_only: bool,
        include_ungrouped: bool,
        status: EventStatus | None,
        search: str | None,
        public_only: bool = False,
    ) -> list[Any]:
        clauses: list[Any] = [JainTirth.is_deleted.is_(False)]
        if group_id is not None:
            clauses.append(JainTirth.group_id == group_id)
        elif ungrouped_only:
            clauses.append(JainTirth.group_id.is_(None))
        elif not include_ungrouped:
            clauses.append(JainTirth.group_id.is_not(None))
        if status is not None:
            clauses.append(JainTirth.status == status.value)
        if search:
            where_cond, _ = self._build_search_expressions(search)
            if where_cond is not None:
                clauses.append(where_cond)
        if public_only:
            clauses.append(JainTirth.is_public.is_(True))
        return clauses

    async def search_detailed(
        self,
        query: str,
        *,
        group_id: UUID | None = None,
        public_only: bool = False,
        status: str | None = None,
        location: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[JainTirth], int]:
        """Keyword search across Jain Tirth title, location, city, state, description, and contacts."""
        where_cond, rank_expr = self._build_search_expressions(query)
        stmt = select(JainTirth).where(JainTirth.is_deleted.is_(False))
        if where_cond is not None:
            stmt = stmt.where(where_cond)
        if group_id is not None:
            stmt = stmt.where(
                or_(JainTirth.group_id == group_id, JainTirth.group_id.is_(None))
            )
        if public_only:
            stmt = stmt.where(JainTirth.is_public.is_(True))
        if status is not None:
            stmt = stmt.where(JainTirth.status == status)
        if location:
            _, _, loc_needle, _ = like_patterns(location)
            stmt = stmt.where(
                or_(
                    ilike_contains(JainTirth.location, loc_needle),
                    ilike_contains(JainTirth.city, loc_needle),
                    ilike_contains(JainTirth.state, loc_needle),
                )
            )

        total = (
            await self.session.execute(
                select(func.count()).select_from(stmt.subquery())
            )
        ).scalar_one()

        if rank_expr is not None:
            stmt = stmt.order_by(rank_expr.asc(), JainTirth.title.asc())
        else:
            stmt = stmt.order_by(JainTirth.title.asc())

        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all()), int(total)

    def _statement(
        self,
        *,
        group_id: UUID | None,
        ungrouped_only: bool = False,
        include_ungrouped: bool = True,
        status: EventStatus | None,
        search: str | None,
        public_only: bool = False,
        order: str = "desc",
    ) -> Select:
        stmt = select(JainTirth).where(
            *self._clauses(
                group_id=group_id,
                ungrouped_only=ungrouped_only,
                include_ungrouped=include_ungrouped,
                status=status,
                search=search,
                public_only=public_only,
            )
        )
        ordering = (
            JainTirth.created_at.asc()
            if order == "asc"
            else JainTirth.created_at.desc()
        )
        return stmt.order_by(ordering)

    async def list_filtered(
        self,
        *,
        group_id: UUID | None = None,
        ungrouped_only: bool = False,
        include_ungrouped: bool = True,
        status: EventStatus | None = None,
        search: str | None = None,
        public_only: bool = False,
        order: str = "desc",
        limit: int = 20,
        offset: int = 0,
    ) -> list[JainTirth]:
        stmt = self._statement(
            group_id=group_id,
            ungrouped_only=ungrouped_only,
            include_ungrouped=include_ungrouped,
            status=status,
            search=search,
            public_only=public_only,
            order=order,
        )
        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all())

    async def count_filtered(
        self,
        *,
        group_id: UUID | None = None,
        ungrouped_only: bool = False,
        include_ungrouped: bool = True,
        status: EventStatus | None = None,
        search: str | None = None,
        public_only: bool = False,
    ) -> int:
        stmt = select(func.count()).select_from(JainTirth).where(
            *self._clauses(
                group_id=group_id,
                ungrouped_only=ungrouped_only,
                include_ungrouped=include_ungrouped,
                status=status,
                search=search,
                public_only=public_only,
            )
        )
        result = await self.session.execute(stmt)
        return int(result.scalar_one())
