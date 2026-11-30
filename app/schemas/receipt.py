from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class ReceiptOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    payment_id: UUID
    receipt_number: str
    receipt_type: str  # "FEE" or "DONATION"
    financial_year: str
    payer_name: str | None = None
    payer_phone: str | None = None
    group_id: UUID | None = None
    group_name: str | None = None
    member_id: UUID | None = None
    order_id: str | None = None
    transaction_id: str | None = None
    amount: Decimal
    currency: str = "INR"
    purpose: str | None = None
    payment_method: str | None = None
    paid_at: datetime | None = None
    download_url: str | None = None
    created_at: datetime | None = None
