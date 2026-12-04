from __future__ import annotations

from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.guest_advertisement_plan import GuestAdvertisementPlan


class GuestAdvertisementPlanRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def list_plans(
        self, *, active_only: bool = True
    ) -> list[GuestAdvertisementPlan]:
        stmt = select(GuestAdvertisementPlan)
        if active_only:
            stmt = stmt.where(GuestAdvertisementPlan.is_active.is_(True))
        result = await self.session.execute(
            stmt.order_by(
                GuestAdvertisementPlan.sort_order.asc(),
                GuestAdvertisementPlan.duration_type.asc(),
                GuestAdvertisementPlan.duration_value.asc(),
                GuestAdvertisementPlan.created_at.asc(),
            )
        )
        return list(result.scalars().all())

    async def get_by_id(self, plan_id: UUID) -> GuestAdvertisementPlan | None:
        return await self.session.get(GuestAdvertisementPlan, plan_id)

    async def get_default(self) -> GuestAdvertisementPlan | None:
        res = await self.session.execute(
            select(GuestAdvertisementPlan)
            .where(
                GuestAdvertisementPlan.is_active.is_(True),
                GuestAdvertisementPlan.is_default.is_(True),
            )
            .order_by(GuestAdvertisementPlan.sort_order.asc())
            .limit(1)
        )
        plan = res.scalar_one_or_none()
        if plan is not None:
            return plan
        fallback = await self.session.execute(
            select(GuestAdvertisementPlan)
            .where(GuestAdvertisementPlan.is_active.is_(True))
            .order_by(
                GuestAdvertisementPlan.sort_order.asc(),
                GuestAdvertisementPlan.duration_value.asc(),
            )
            .limit(1)
        )
        return fallback.scalar_one_or_none()

    async def create(self, **kwargs) -> GuestAdvertisementPlan:
        plan = GuestAdvertisementPlan(**kwargs)
        self.session.add(plan)
        await self.session.flush()
        await self.session.refresh(plan)
        return plan

    async def clear_default_except(self, keep_id: UUID | None = None) -> None:
        stmt = update(GuestAdvertisementPlan).values(is_default=False)
        if keep_id is not None:
            stmt = stmt.where(GuestAdvertisementPlan.id != keep_id)
        await self.session.execute(stmt)

    async def delete(self, plan: GuestAdvertisementPlan) -> None:
        await self.session.delete(plan)
        await self.session.flush()
