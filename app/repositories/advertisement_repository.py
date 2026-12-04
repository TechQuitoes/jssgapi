from __future__ import annotations

from uuid import UUID

from sqlalchemy import String, and_, case, cast, func, or_, select

from app.core.constants import AdvertisementStatus
from app.models.advertisement import Advertisement
from app.models.group import SocialGroup
from app.models.payment import Payment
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


class AdvertisementRepository(BaseRepository[Advertisement]):
    model = Advertisement

    @staticmethod
    def _ad_term_condition(term: str):
        _, prefix, contains, _ = like_patterns(term)
        group_match = Advertisement.group_id.in_(
            select(SocialGroup.id).where(
                SocialGroup.is_deleted.is_(False),
                or_(
                    ilike_contains(SocialGroup.name, contains),
                    ilike_contains(SocialGroup.city, contains),
                    ilike_contains(SocialGroup.state, contains),
                    ilike_contains(SocialGroup.group_id, contains),
                ),
            )
        )
        payment_match = Advertisement.payment_id.in_(
            select(Payment.id).where(
                or_(
                    ilike_contains(Payment.provider_reference, contains),
                    ilike_contains(Payment.order_id, contains),
                )
            )
        )
        conds = [
            ilike_contains(Advertisement.title, contains),
            ilike_contains(Advertisement.description, contains),
            ilike_contains(Advertisement.person_name, contains),
            *phone_match_conditions(Advertisement.mobile_number, term),
            ilike_contains(Advertisement.placement, contains),
            ilike_contains(Advertisement.status, contains),
            ilike_contains(Advertisement.target_url, contains),
            ilike_contains(Advertisement.guest_plan_label, contains),
            ilike_prefix(cast(Advertisement.id, String), prefix),
            group_match,
            payment_match,
        ]
        if is_valid_uuid(term):
            conds.append(Advertisement.id == UUID(term))
        return or_(*conds)

    @classmethod
    def build_search_expressions(cls, query: str):
        clean_q = query.strip()
        if not clean_q:
            return None, None
        escaped, prefix, contains, word_prefix = like_patterns(clean_q)
        tokens = [t for t in clean_q.split() if t]
        where_cond = combine_token_search(
            cls._ad_term_condition(clean_q),
            tokens,
            cls._ad_term_condition,
        )
        rank_expr = case(
            (ilike_exact(Advertisement.title, escaped), 1),
            (ilike_prefix(Advertisement.title, prefix), 2),
            (ilike_word_prefix(Advertisement.title, word_prefix), 3),
            (ilike_prefix(Advertisement.person_name, prefix), 4),
            (ilike_contains(Advertisement.title, contains), 5),
            (ilike_contains(Advertisement.person_name, contains), 6),
            (ilike_contains(Advertisement.placement, contains), 7),
            else_=20,
        )
        return where_cond, rank_expr

    async def search_detailed(
        self,
        query: str,
        *,
        group_id: UUID | None = None,
        status: str | None = None,
        location: str | None = None,
        active_approved_only: bool = False,
        advertiser_id: UUID | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Advertisement], int]:
        """Keyword search across advertisement title, advertiser, mobile, placement, and group."""
        where_cond, rank_expr = self.build_search_expressions(query)
        stmt = select(Advertisement).where(Advertisement.is_deleted.is_(False))
        if where_cond is not None:
            stmt = stmt.where(where_cond)
        if group_id is not None:
            stmt = stmt.where(
                or_(
                    Advertisement.group_id == group_id,
                    Advertisement.group_id.is_(None),
                )
            )
        if active_approved_only:
            active_approved = and_(
                Advertisement.is_active.is_(True),
                Advertisement.status == AdvertisementStatus.APPROVED.value,
            )
            if advertiser_id is not None:
                stmt = stmt.where(
                    or_(active_approved, Advertisement.advertiser_id == advertiser_id)
                )
            else:
                stmt = stmt.where(active_approved)
        if status is not None:
            stmt = stmt.where(Advertisement.status == status)
        if location:
            _, _, loc_needle, _ = like_patterns(location)
            stmt = stmt.where(
                Advertisement.group_id.in_(
                    select(SocialGroup.id).where(
                        SocialGroup.is_deleted.is_(False),
                        or_(
                            ilike_contains(SocialGroup.city, loc_needle),
                            ilike_contains(SocialGroup.state, loc_needle),
                            ilike_contains(SocialGroup.name, loc_needle),
                        ),
                    )
                )
            )

        total = (
            await self.session.execute(
                select(func.count()).select_from(stmt.subquery())
            )
        ).scalar_one()

        if rank_expr is not None:
            stmt = stmt.order_by(rank_expr.asc(), Advertisement.created_at.desc())
        else:
            stmt = stmt.order_by(Advertisement.created_at.desc())

        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all()), int(total)

    async def list_active(self, limit: int = 50) -> list[Advertisement]:
        result = await self.session.execute(
            select(Advertisement)
            .where(
                Advertisement.is_deleted.is_(False),
                Advertisement.is_active.is_(True),
                Advertisement.status == AdvertisementStatus.APPROVED.value,
            )
            .order_by(Advertisement.created_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def list_by_placement(self, placement: str) -> list[Advertisement]:
        result = await self.session.execute(
            select(Advertisement)
            .where(
                Advertisement.is_deleted.is_(False),
                Advertisement.is_active.is_(True),
                Advertisement.placement == placement,
                Advertisement.status == AdvertisementStatus.APPROVED.value,
            )
            .order_by(Advertisement.created_at.desc())
        )
        return list(result.scalars().all())
