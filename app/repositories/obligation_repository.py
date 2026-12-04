from __future__ import annotations

import uuid
from typing import Sequence

from sqlalchemy import String, case, cast, func, or_, select
from sqlalchemy.orm import selectinload

from app.models.fee import Fee
from app.models.group import SocialGroup
from app.models.group_payment_obligation import GroupPaymentObligation
from app.models.location import Location
from app.models.payment import Payment, PaymentTransaction
from app.models.receipt import Receipt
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


class GroupPaymentObligationRepository(BaseRepository[GroupPaymentObligation]):
    model = GroupPaymentObligation

    async def get_by_group_and_period(
        self, group_id: uuid.UUID, billing_period: str
    ) -> GroupPaymentObligation | None:
        stmt = (
            select(GroupPaymentObligation)
            .where(
                GroupPaymentObligation.group_id == group_id,
                GroupPaymentObligation.billing_period == billing_period,
            )
            .options(
                selectinload(GroupPaymentObligation.payments),
                selectinload(GroupPaymentObligation.transactions),
            )
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_id_for_update(
        self, obligation_id: uuid.UUID
    ) -> GroupPaymentObligation | None:
        """Fetch obligation with a row-level lock (FOR UPDATE) to serialize concurrent payments."""
        stmt = (
            select(GroupPaymentObligation)
            .where(GroupPaymentObligation.id == obligation_id)
            .with_for_update()
            .options(
                selectinload(GroupPaymentObligation.payments),
                selectinload(GroupPaymentObligation.transactions),
            )
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_payment_link_id(
        self, payment_link_id: str
    ) -> GroupPaymentObligation | None:
        stmt = (
            select(GroupPaymentObligation)
            .where(GroupPaymentObligation.active_payment_link_id == payment_link_id)
            .options(
                selectinload(GroupPaymentObligation.payments),
                selectinload(GroupPaymentObligation.transactions),
            )
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_payment_link_id_for_update(
        self, payment_link_id: str
    ) -> GroupPaymentObligation | None:
        stmt = (
            select(GroupPaymentObligation)
            .where(GroupPaymentObligation.active_payment_link_id == payment_link_id)
            .with_for_update()
            .options(
                selectinload(GroupPaymentObligation.payments),
                selectinload(GroupPaymentObligation.transactions),
            )
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    @staticmethod
    def _obligation_term_condition(term: str):
        _, prefix, contains, _ = like_patterns(term)
        group_match = GroupPaymentObligation.group_id.in_(
            select(SocialGroup.id).where(
                SocialGroup.is_deleted.is_(False),
                or_(
                    ilike_contains(SocialGroup.name, contains),
                    ilike_contains(SocialGroup.name_hi, contains),
                    ilike_contains(SocialGroup.group_id, contains),
                    ilike_contains(SocialGroup.city, contains),
                    ilike_contains(SocialGroup.state, contains),
                    ilike_contains(SocialGroup.contact_name, contains),
                    *phone_match_conditions(SocialGroup.contact_phone, term),
                    SocialGroup.location_id.in_(
                        select(Location.id).where(
                            or_(
                                ilike_contains(Location.name, contains),
                                ilike_contains(Location.city, contains),
                                ilike_contains(Location.state, contains),
                            )
                        )
                    ),
                ),
            )
        )
        fee_match = GroupPaymentObligation.fee_id.in_(
            select(Fee.id).where(
                or_(
                    ilike_contains(Fee.title, contains),
                    ilike_contains(Fee.financial_year, contains),
                )
            )
        )
        payment_match = (
            select(Payment.id)
            .where(
                Payment.obligation_id == GroupPaymentObligation.id,
                or_(
                    ilike_contains(Payment.order_id, contains),
                    ilike_contains(Payment.provider_reference, contains),
                    ilike_contains(Payment.payment_link_id, contains),
                    select(Receipt.id)
                    .where(
                        Receipt.payment_id == Payment.id,
                        ilike_contains(Receipt.receipt_number, contains),
                    )
                    .exists(),
                ),
            )
            .exists()
        )
        tx_match = (
            select(PaymentTransaction.id)
            .where(
                PaymentTransaction.obligation_id == GroupPaymentObligation.id,
                or_(
                    ilike_contains(PaymentTransaction.razorpay_order_id, contains),
                    ilike_contains(PaymentTransaction.razorpay_payment_id, contains),
                    ilike_contains(PaymentTransaction.razorpay_payment_link_id, contains),
                    ilike_contains(PaymentTransaction.provider_transaction_id, contains),
                ),
            )
            .exists()
        )
        conds = [
            ilike_contains(GroupPaymentObligation.group_name, contains),
            ilike_contains(GroupPaymentObligation.billing_period, contains),
            ilike_contains(GroupPaymentObligation.status, contains),
            ilike_contains(GroupPaymentObligation.active_payment_link_id, contains),
            ilike_contains(GroupPaymentObligation.notes, contains),
            ilike_prefix(cast(GroupPaymentObligation.id, String), prefix),
            group_match,
            fee_match,
            payment_match,
            tx_match,
        ]
        if is_valid_uuid(term):
            parsed = uuid.UUID(term)
            conds.extend(
                [
                    GroupPaymentObligation.id == parsed,
                    GroupPaymentObligation.group_id == parsed,
                ]
            )
        return or_(*conds)

    @classmethod
    def _build_search_expressions(cls, query: str):
        clean_q = query.strip()
        if not clean_q:
            return None, None
        escaped, prefix, contains, word_prefix = like_patterns(clean_q)
        tokens = [t for t in clean_q.split() if t]
        where_cond = combine_token_search(
            cls._obligation_term_condition(clean_q),
            tokens,
            cls._obligation_term_condition,
        )
        rank_expr = case(
            (ilike_exact(GroupPaymentObligation.group_name, escaped), 1),
            (ilike_exact(GroupPaymentObligation.billing_period, escaped), 2),
            (ilike_prefix(GroupPaymentObligation.group_name, prefix), 3),
            (ilike_word_prefix(GroupPaymentObligation.group_name, word_prefix), 4),
            (ilike_prefix(GroupPaymentObligation.billing_period, prefix), 5),
            (ilike_prefix(GroupPaymentObligation.status, prefix), 6),
            (ilike_contains(GroupPaymentObligation.group_name, contains), 7),
            else_=20,
        )
        return where_cond, rank_expr

    async def list_for_period(
        self,
        billing_period: str,
        *,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[Sequence[GroupPaymentObligation], int]:
        stmt = select(GroupPaymentObligation).where(
            GroupPaymentObligation.billing_period == billing_period
        )
        rank_expr = None
        if search and search.strip():
            where_cond, rank_expr = self._build_search_expressions(search.strip())
            if where_cond is not None:
                stmt = stmt.where(where_cond)

        total = (
            await self.session.execute(select(func.count()).select_from(stmt.subquery()))
        ).scalar_one()

        order_clauses = (
            [rank_expr.asc(), GroupPaymentObligation.group_name.asc()]
            if rank_expr is not None
            else [GroupPaymentObligation.group_name.asc()]
        )
        result = await self.session.execute(
            stmt.order_by(*order_clauses).limit(limit).offset(offset)
        )
        return result.scalars().all(), total

    async def search_detailed(
        self,
        query: str,
        *,
        group_id: uuid.UUID | None = None,
        billing_period: str | None = None,
        status: str | None = None,
        location: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[GroupPaymentObligation], int]:
        """Keyword search across group fee obligations, group codes, billing periods, and payment IDs."""
        where_cond, rank_expr = self._build_search_expressions(query)
        stmt = select(GroupPaymentObligation)
        if where_cond is not None:
            stmt = stmt.where(where_cond)
        if group_id is not None:
            stmt = stmt.where(GroupPaymentObligation.group_id == group_id)
        if billing_period:
            stmt = stmt.where(GroupPaymentObligation.billing_period == billing_period)
        if status is not None:
            stmt = stmt.where(GroupPaymentObligation.status == status)
        if location:
            _, _, loc_needle, _ = like_patterns(location)
            stmt = stmt.where(
                GroupPaymentObligation.group_id.in_(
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
            await self.session.execute(select(func.count()).select_from(stmt.subquery()))
        ).scalar_one()

        if rank_expr is not None:
            stmt = stmt.order_by(
                rank_expr.asc(),
                GroupPaymentObligation.billing_period.desc(),
                GroupPaymentObligation.group_name.asc(),
            )
        else:
            stmt = stmt.order_by(
                GroupPaymentObligation.billing_period.desc(),
                GroupPaymentObligation.group_name.asc(),
            )

        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all()), int(total)
