from __future__ import annotations

from uuid import UUID

from sqlalchemy import String, case, cast, or_, select

from app.models.group import SocialGroup
from app.models.location import Location
from app.models.member import Member
from app.models.payment import Payment, PaymentTransaction
from app.models.receipt import Receipt
from app.repositories.base_repository import BaseRepository
from app.repositories.search_utils import (
    combine_token_search,
    ilike_contains,
    ilike_exact,
    ilike_prefix,
    like_patterns,
    phone_match_conditions,
)
from app.utils.helpers import is_valid_uuid


class PaymentRepository(BaseRepository[Payment]):
    model = Payment

    @staticmethod
    def _contribution_term_condition(term: str):
        _, prefix, contains, _ = like_patterns(term)
        member_match = Payment.member_id.in_(
            select(Member.id).where(
                Member.is_deleted.is_(False),
                or_(
                    ilike_contains(Member.first_name, contains),
                    ilike_contains(Member.middle_name, contains),
                    ilike_contains(Member.last_name, contains),
                    ilike_contains(Member.membership_number, contains),
                    *phone_match_conditions(Member.contact_phone, term),
                    ilike_contains(Member.profile_data["full_name"].astext, contains),
                    ilike_contains(Member.profile_data["city"].astext, contains),
                    Member.location_id.in_(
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
        group_match = Payment.group_id.in_(
            select(SocialGroup.id).where(
                SocialGroup.is_deleted.is_(False),
                or_(
                    ilike_contains(SocialGroup.name, contains),
                    ilike_contains(SocialGroup.group_id, contains),
                    ilike_contains(SocialGroup.city, contains),
                    ilike_contains(SocialGroup.state, contains),
                ),
            )
        )
        receipt_match = (
            select(Receipt.id)
            .where(
                Receipt.payment_id == Payment.id,
                ilike_contains(Receipt.receipt_number, contains),
            )
            .exists()
        )
        conds = [
            ilike_contains(Payment.order_id, contains),
            ilike_contains(Payment.provider_reference, contains),
            ilike_contains(Payment.provider, contains),
            ilike_contains(Payment.provider_metadata, contains),
            ilike_prefix(cast(Payment.amount, String), prefix),
            ilike_prefix(cast(Payment.id, String), prefix),
            member_match,
            group_match,
            receipt_match,
        ]
        if is_valid_uuid(term):
            parsed = UUID(term)
            conds.extend(
                [
                    Payment.id == parsed,
                    Payment.member_id == parsed,
                    Payment.group_id == parsed,
                ]
            )
        return or_(*conds)

    @classmethod
    def build_contribution_search_expressions(cls, query: str):
        clean_q = query.strip()
        if not clean_q:
            return None, None
        escaped, prefix, contains, _ = like_patterns(clean_q)
        tokens = [t for t in clean_q.split() if t]
        where_cond = combine_token_search(
            cls._contribution_term_condition(clean_q),
            tokens,
            cls._contribution_term_condition,
        )
        rank_expr = case(
            (ilike_exact(Payment.order_id, escaped), 1),
            (ilike_exact(Payment.provider_reference, escaped), 1),
            (ilike_prefix(Payment.order_id, prefix), 2),
            (ilike_prefix(Payment.provider_reference, prefix), 2),
            (ilike_contains(Payment.provider_metadata, contains), 3),
            (ilike_contains(Payment.order_id, contains), 4),
            else_=10,
        )
        return where_cond, rank_expr

    async def get_by_order_id(self, order_id: str) -> Payment | None:
        result = await self.session.execute(
            select(Payment).where(Payment.order_id == order_id)
        )
        return result.scalar_one_or_none()

    async def get_by_payment_link_id(self, payment_link_id: str) -> Payment | None:
        result = await self.session.execute(
            select(Payment).where(Payment.payment_link_id == payment_link_id)
        )
        return result.scalar_one_or_none()

    async def list_for_member(
        self, member_id, limit: int, offset: int
    ) -> list[Payment]:
        result = await self.session.execute(
            select(Payment)
            .where(Payment.member_id == member_id)
            .order_by(Payment.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all())

    async def list_for_obligation(
        self, obligation_id, limit: int = 100, offset: int = 0
    ) -> list[Payment]:
        result = await self.session.execute(
            select(Payment)
            .where(Payment.obligation_id == obligation_id)
            .order_by(Payment.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all())


class PaymentTransactionRepository(BaseRepository[PaymentTransaction]):
    model = PaymentTransaction

    async def get_by_razorpay_payment_id(
        self, razorpay_payment_id: str
    ) -> PaymentTransaction | None:
        result = await self.session.execute(
            select(PaymentTransaction).where(
                PaymentTransaction.razorpay_payment_id == razorpay_payment_id
            )
        )
        return result.scalar_one_or_none()

    async def list_for_obligation(
        self, obligation_id, limit: int = 100
    ) -> list[PaymentTransaction]:
        result = await self.session.execute(
            select(PaymentTransaction)
            .where(PaymentTransaction.obligation_id == obligation_id)
            .order_by(PaymentTransaction.created_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def create_for_payment(
        self,
        payment: Payment,
        transaction_type: str,
        status: str,
        **kwargs,
    ) -> PaymentTransaction:
        return await self.create(
            payment_id=payment.id,
            transaction_type=transaction_type,
            status=status,
            **kwargs,
        )

