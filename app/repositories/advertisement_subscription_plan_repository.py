from __future__ import annotations

from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.advertisement_subscription_plan import AdvertisementSubscriptionPlan


class AdvertisementSubscriptionPlanRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def list_plans(
        self,
        *,
        active_only: bool = True,
        target_role: str | None = None,
    ) -> list[AdvertisementSubscriptionPlan]:
        stmt = select(AdvertisementSubscriptionPlan)
        if active_only:
            stmt = stmt.where(AdvertisementSubscriptionPlan.is_active.is_(True))
        if target_role is not None:
            stmt = stmt.where(
                AdvertisementSubscriptionPlan.target_role == target_role.upper()
            )
        result = await self.session.execute(
            stmt.order_by(
                AdvertisementSubscriptionPlan.sort_order.asc(),
                AdvertisementSubscriptionPlan.duration_type.asc(),
                AdvertisementSubscriptionPlan.duration_value.asc(),
                AdvertisementSubscriptionPlan.months.asc(),
                AdvertisementSubscriptionPlan.created_at.asc(),
            )
        )
        return list(result.scalars().all())

    async def list_for_role(
        self,
        role: str,
        *,
        active_only: bool = True,
        allow_fallback: bool = True,
    ) -> list[AdvertisementSubscriptionPlan]:
        norm_role = (role or "ALL").strip().upper()
        plans = await self.list_plans(
            active_only=active_only, target_role=norm_role
        )
        if plans or not allow_fallback or norm_role == "ALL":
            return plans
        return await self.list_plans(active_only=active_only, target_role="ALL")

    async def get_by_id(
        self, plan_id: UUID
    ) -> AdvertisementSubscriptionPlan | None:
        return await self.session.get(AdvertisementSubscriptionPlan, plan_id)

    async def get_by_months(
        self,
        months: int,
        *,
        target_role: str = "ALL",
        allow_fallback: bool = True,
    ) -> AdvertisementSubscriptionPlan | None:
        norm_role = (target_role or "ALL").strip().upper()
        result = await self.session.execute(
            select(AdvertisementSubscriptionPlan)
            .where(
                AdvertisementSubscriptionPlan.target_role == norm_role,
                AdvertisementSubscriptionPlan.months == months,
            )
            .order_by(AdvertisementSubscriptionPlan.sort_order.asc())
            .limit(1)
        )
        plan = result.scalar_one_or_none()
        if plan is not None or not allow_fallback or norm_role == "ALL":
            return plan
        fallback = await self.session.execute(
            select(AdvertisementSubscriptionPlan)
            .where(
                AdvertisementSubscriptionPlan.target_role == "ALL",
                AdvertisementSubscriptionPlan.months == months,
            )
            .order_by(AdvertisementSubscriptionPlan.sort_order.asc())
            .limit(1)
        )
        return fallback.scalar_one_or_none()

    async def get_default(
        self, *, target_role: str = "ALL"
    ) -> AdvertisementSubscriptionPlan | None:
        plans = await self.list_for_role(
            target_role, active_only=True, allow_fallback=True
        )
        for plan in plans:
            if plan.is_default:
                return plan
        return plans[0] if plans else None

    async def create(self, **kwargs) -> AdvertisementSubscriptionPlan:
        plan = AdvertisementSubscriptionPlan(**kwargs)
        self.session.add(plan)
        await self.session.flush()
        await self.session.refresh(plan)
        return plan

    async def clear_default_except(
        self, *, target_role: str, keep_id: UUID | None = None
    ) -> None:
        stmt = (
            update(AdvertisementSubscriptionPlan)
            .where(AdvertisementSubscriptionPlan.target_role == target_role.upper())
            .values(is_default=False)
        )
        if keep_id is not None:
            stmt = stmt.where(AdvertisementSubscriptionPlan.id != keep_id)
        await self.session.execute(stmt)

    async def delete(self, plan: AdvertisementSubscriptionPlan) -> None:
        await self.session.delete(plan)
        await self.session.flush()
