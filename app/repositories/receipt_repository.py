from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.models.receipt import Receipt, ReceiptCounter
from app.repositories.base_repository import BaseRepository


class ReceiptRepository(BaseRepository[Receipt]):
    model = Receipt

    async def get_by_payment_id(self, payment_id: uuid.UUID) -> Receipt | None:
        result = await self.session.execute(
            select(Receipt).where(Receipt.payment_id == payment_id)
        )
        return result.scalar_one_or_none()

    async def get_by_receipt_number(self, receipt_number: str) -> Receipt | None:
        result = await self.session.execute(
            select(Receipt).where(Receipt.receipt_number == receipt_number)
        )
        return result.scalar_one_or_none()

    async def allocate_next_number(self, series: str, financial_year: str) -> int:
        """Atomically increment and return the next sequential receipt number for a series & FY."""
        stmt = (
            select(ReceiptCounter)
            .where(
                ReceiptCounter.series == series,
                ReceiptCounter.financial_year == financial_year,
            )
            .with_for_update()
        )
        result = await self.session.execute(stmt)
        counter = result.scalar_one_or_none()

        if counter is None:
            counter = ReceiptCounter(
                series=series,
                financial_year=financial_year,
                last_number=1,
            )
            self.session.add(counter)
            await self.session.flush()
            return 1

        counter.last_number += 1
        await self.session.flush()
        return counter.last_number
