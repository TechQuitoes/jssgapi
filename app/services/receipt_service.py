"""Receipt Service for generating, storing, and retrieving payment receipts."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.core.constants import PaymentWorkflow
from app.core.exceptions import NotFoundException
from app.models.group import SocialGroup
from app.models.group_payment_obligation import GroupPaymentObligation
from app.models.member import Member
from app.models.payment import Payment, PaymentTransaction
from app.models.receipt import Receipt
from app.models.user import User
from app.repositories.receipt_repository import ReceiptRepository
from app.services.media_storage import get_storage
from app.services.pdf_receipt_generator import PDFReceiptGenerator
from app.utils.helpers import financial_year_for

logger = logging.getLogger(__name__)
settings = get_settings()

try:
    _IST = ZoneInfo("Asia/Kolkata")
except Exception:
    _IST = timezone(timedelta(hours=5, minutes=30))


def _format_short_fy(full_fy: str) -> str:
    """Turn '2026-2027' into '26-27'."""
    parts = full_fy.split("-")
    if len(parts) == 2 and len(parts[0]) == 4 and len(parts[1]) == 4:
        return f"{parts[0][2:]}-{parts[1][2:]}"
    return full_fy


def _format_receipt_date(dt: datetime | None = None) -> str:
    """Format date as ddmmyyyy in IST for receipt numbers."""
    target = dt or datetime.now(timezone.utc)
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return target.astimezone(_IST).strftime("%d%m%Y")


class ReceiptService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.receipts = ReceiptRepository(session)

    async def get_by_payment_id(self, payment_id: uuid.UUID) -> Receipt | None:
        return await self.receipts.get_by_payment_id(payment_id)

    async def get_by_receipt_number(self, receipt_number: str) -> Receipt | None:
        return await self.receipts.get_by_receipt_number(receipt_number)

    async def get_or_create_receipt(
        self,
        payment: Payment,
        *,
        donor_name: str | None = None,
        donor_phone: str | None = None,
        purpose: str | None = None,
        notes: str | None = None,
    ) -> Receipt:
        """Create or return existing receipt for a successful payment.

        Strictly idempotent: if a receipt already exists for this payment_id,
        it is returned immediately.
        """
        existing = await self.receipts.get_by_payment_id(payment.id)
        if existing is not None:
            return existing

        # 1. Determine Receipt Type, Counter Series, and Number Prefix
        is_donation = payment.workflow == PaymentWorkflow.MEMBER_CONTRIBUTION.value
        is_advertisement = payment.workflow in (
            PaymentWorkflow.GUEST_ADVERTISEMENT.value,
            PaymentWorkflow.ADVERTISEMENT_SUBSCRIPTION.value,
        )
        if is_donation:
            receipt_type = "DONATION"
            series = "DON"
            num_prefix = "don"
        elif is_advertisement:
            receipt_type = "ADVERTISEMENT"
            series = "ADV"
            num_prefix = "adv"
        else:
            receipt_type = "FEE"
            series = "ANNUAL"
            num_prefix = "annual"

        # 2. Determine Financial Year
        fy = None
        if payment.obligation_id:
            obl_res = await self.session.execute(
                select(GroupPaymentObligation.billing_period).where(
                    GroupPaymentObligation.id == payment.obligation_id
                )
            )
            fy = obl_res.scalar_one_or_none()
        if not fy:
            fy = financial_year_for(payment.paid_at) if payment.paid_at else financial_year_for()

        # 3. Allocate Next Sequential Number: JSSG_{don|annual|adv}_{ddmmyyyy}_{seq:04d}
        next_num = await self.receipts.allocate_next_number(series=series, financial_year=fy)
        date_str = _format_receipt_date(payment.paid_at or getattr(payment, "created_at", None))
        receipt_number = f"JSSG_{num_prefix}_{date_str}_{next_num:04d}"

        # 4. Extract Entity Details (Group, Member, Donor, Payer User)
        group_name: str | None = None
        if payment.group_id:
            grp_res = await self.session.execute(
                select(SocialGroup.name).where(SocialGroup.id == payment.group_id)
            )
            group_name = grp_res.scalar_one_or_none()

        payer_name = donor_name
        payer_phone = donor_phone
        member: Member | None = None
        if payment.member_id:
            m_res = await self.session.execute(
                select(Member)
                .options(selectinload(Member.group))
                .where(Member.id == payment.member_id)
            )
            member = m_res.scalar_one_or_none()
            if member:
                if not payer_name:
                    payer_name = f"{member.first_name} {member.last_name or ''}".strip()
                if not payer_phone and hasattr(member, "contact_phone"):
                    payer_phone = member.contact_phone
                if not group_name and member.group:
                    group_name = member.group.name

        # Parse provider_metadata for additional details if available
        meta: dict[str, Any] = {}
        if payment.provider_metadata:
            try:
                meta = (
                    json.loads(payment.provider_metadata)
                    if isinstance(payment.provider_metadata, str)
                    else payment.provider_metadata
                )
            except Exception:
                meta = {}

        if not payer_name and (meta.get("donor_name") or meta.get("person_name")):
            payer_name = meta.get("donor_name") or meta.get("person_name")
        if not payer_phone and (meta.get("donor_phone") or meta.get("mobile_number")):
            payer_phone = meta.get("donor_phone") or meta.get("mobile_number")

        # Fallback to created_by User if payer_name/phone still missing
        if (not payer_name or not payer_phone) and getattr(payment, "created_by", None):
            u_res = await self.session.execute(
                select(User).where(User.id == payment.created_by).limit(1)
            )
            payer_user = u_res.scalar_one_or_none()
            if payer_user:
                if not payer_name and payer_user.full_name:
                    payer_name = payer_user.full_name
                if not payer_phone and payer_user.phone_number:
                    payer_phone = payer_user.phone_number

        if not purpose and (meta.get("purpose") or meta.get("title")):
            purpose = meta.get("purpose") or (
                f"Advertisement: {meta.get('title')}" if meta.get("title") else None
            )
        if not notes and meta.get("notes"):
            raw_n = meta.get("notes")
            if isinstance(raw_n, str):
                notes = raw_n
            elif isinstance(raw_n, dict):
                n_v = raw_n.get("notes") or raw_n.get("purpose")
                notes = str(n_v) if n_v and isinstance(n_v, (str, int, float)) else None

        # 5. Extract Payment Method and Transaction Reference
        payment_method = meta.get("payment_method")
        transaction_id = payment.provider_reference

        if not payment_method or not transaction_id:
            tx_res = await self.session.execute(
                select(PaymentTransaction)
                .where(PaymentTransaction.payment_id == payment.id)
                .order_by(PaymentTransaction.created_at.desc())
                .limit(1)
            )
            latest_tx = tx_res.scalar_one_or_none()
            if latest_tx:
                if not payment_method:
                    payment_method = latest_tx.payment_method
                if not transaction_id:
                    transaction_id = (
                        latest_tx.razorpay_payment_id
                        or latest_tx.provider_transaction_id
                    )

        if not payment_method:
            payment_method = "ONLINE (Razorpay)" if payment.provider and payment.provider.lower() == "razorpay" else payment.provider

        # 6. Extract Member Count and Rate for Group Fee
        member_count: int | None = None
        rate_per_member: float | None = None
        if receipt_type == "FEE" and payment.obligation_id:
            obl_res = await self.session.execute(
                select(GroupPaymentObligation).where(
                    GroupPaymentObligation.id == payment.obligation_id
                )
            )
            obl = obl_res.scalar_one_or_none()
            if obl:
                member_count = obl.member_count_snapshot
                rate_per_member = float(obl.rate_per_member)

        # 7. Generate PDF Bytes
        pdf_bytes = PDFReceiptGenerator.generate_receipt_pdf(
            receipt_type=receipt_type,
            receipt_number=receipt_number,
            financial_year=fy,
            amount=payment.amount,
            currency=payment.currency,
            paid_at=payment.paid_at or payment.created_at,
            payer_name=payer_name,
            payer_phone=payer_phone,
            group_name=group_name,
            purpose=purpose,
            payment_method=payment_method,
            order_id=payment.order_id,
            transaction_id=transaction_id,
            member_count=member_count,
            rate_per_member=rate_per_member,
            notes=notes,
        )

        # 8. Upload to Media Storage
        storage = get_storage()
        clean_num = receipt_number.replace("/", "-")
        storage_key = f"receipts/{fy}/{clean_num}.pdf"

        public_url = ""
        try:
            public_url = storage.upload_bytes(storage_key, pdf_bytes, "application/pdf")
        except Exception as exc:
            logger.warning("Failed to upload receipt PDF to storage: %s", exc)

        # Always build canonical API download URL as primary fallback
        base_url = settings.public_base_url.rstrip("/") if settings.public_base_url else ""
        canonical_download_url = f"{base_url}/api/v1/payments/{payment.id}/receipt/download"
        download_url = public_url if (public_url and storage.serves_public_urls) else canonical_download_url

        # 9. Create Receipt Row
        receipt = await self.receipts.create(
            payment_id=payment.id,
            receipt_number=receipt_number,
            receipt_type=receipt_type,
            financial_year=fy,
            payer_name=payer_name,
            payer_phone=payer_phone,
            group_id=payment.group_id,
            group_name=group_name,
            member_id=payment.member_id,
            order_id=payment.order_id,
            transaction_id=transaction_id,
            amount=payment.amount,
            currency=payment.currency,
            purpose=purpose,
            payment_method=payment_method,
            paid_at=payment.paid_at or payment.created_at,
            storage_key=storage_key,
            download_url=download_url,
            created_by=getattr(payment, "created_by", None),
        )

        # Update metadata on payment with receipt number and URL
        try:
            meta["receipt_number"] = receipt_number
            meta["receipt_url"] = download_url
            payment.provider_metadata = json.dumps(meta)
        except Exception:
            pass

        await self.session.flush()
        return receipt

    async def get_receipt_pdf_bytes(self, receipt: Receipt) -> tuple[bytes, str]:
        """Fetch PDF bytes from storage or regenerate if missing.

        Returns (pdf_bytes, filename).
        """
        filename = f"{receipt.receipt_number.replace('/', '-')}.pdf"
        storage = get_storage()

        if receipt.storage_key:
            try:
                pdf_bytes = storage.read_bytes(receipt.storage_key)
                if pdf_bytes:
                    return pdf_bytes, filename
            except Exception:
                logger.info("Receipt not found in storage, regenerating on the fly: %s", receipt.storage_key)

        member_count: int | None = None
        rate_per_member: float | None = None
        if receipt.receipt_type == "FEE":
            pay_res = await self.session.execute(
                select(Payment.obligation_id).where(Payment.id == receipt.payment_id)
            )
            obligation_id = pay_res.scalar_one_or_none()
            if obligation_id:
                obl_res = await self.session.execute(
                    select(GroupPaymentObligation).where(
                        GroupPaymentObligation.id == obligation_id
                    )
                )
                obl = obl_res.scalar_one_or_none()
                if obl:
                    member_count = obl.member_count_snapshot
                    rate_per_member = float(obl.rate_per_member)

        # Regenerate on the fly if missing from storage
        pdf_bytes = PDFReceiptGenerator.generate_receipt_pdf(
            receipt_type=receipt.receipt_type,
            receipt_number=receipt.receipt_number,
            financial_year=receipt.financial_year,
            amount=receipt.amount,
            currency=receipt.currency,
            paid_at=receipt.paid_at,
            payer_name=receipt.payer_name,
            payer_phone=receipt.payer_phone,
            group_name=receipt.group_name,
            purpose=receipt.purpose,
            payment_method=receipt.payment_method,
            order_id=receipt.order_id,
            transaction_id=receipt.transaction_id,
            member_count=member_count,
            rate_per_member=rate_per_member,
        )
        return pdf_bytes, filename
