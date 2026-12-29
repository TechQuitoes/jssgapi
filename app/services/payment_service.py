from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Integer, String, and_, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.core.constants import (
    AuditAction,
    FeeStatus,
    GroupObligationStatus,
    PaymentStatus,
    PaymentWorkflow,
)
from app.core.exceptions import BadRequestException, ForbiddenException, NotFoundException
from app.integrations.razorpay import (
    cancel_razorpay_payment_link,
    create_razorpay_order,
    create_razorpay_payment_link,
    fetch_razorpay_payment,
    fetch_razorpay_payment_link,
    verify_razorpay_payment_signature,
    verify_razorpay_webhook_signature,
)
from app.models.fee import Fee
from app.models.group import SocialGroup
from app.models.group_payment_obligation import GroupPaymentObligation
from app.models.member import Member
from app.models.notification import Notification
from app.models.payment import Payment, PaymentTransaction
from app.models.receipt import Receipt
from app.models.user import User
from app.models.webhook_event import WebhookEvent
from app.repositories.group_repository import GroupRepository
from app.repositories.obligation_repository import GroupPaymentObligationRepository
from app.repositories.payment_repository import (
    PaymentRepository,
    PaymentTransactionRepository,
)
from app.repositories.webhook_event_repository import WebhookEventRepository
from app.schemas.group_payment import (
    GroupObligationOut,
    GroupPaymentDetailOut,
    GroupPaymentLinkResponse,
    GroupPaymentOrderCreateResponse,
    GroupPaymentTransactionOut,
    PaymentSummaryOut,
)
from app.services.audit_service import AuditService
from app.services.receipt_service import ReceiptService
from app.utils.helpers import financial_year_for, format_to_dd_mm_yyyy

logger = logging.getLogger(__name__)
settings = get_settings()


class PaymentService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.payments = PaymentRepository(session)
        self.transactions = PaymentTransactionRepository(session)
        self.obligations = GroupPaymentObligationRepository(session)
        self.webhook_events = WebhookEventRepository(session)
        self.groups = GroupRepository(session)
        self.audit = AuditService(session)
        self.receipt_service = ReceiptService(session)

    # ── Group Payment Obligations & Ledger ──────────────────────────────

    async def _materialize_missing_obligations(self, period: str) -> None:
        """Batch-materialize initial obligation records for active groups if not yet created.

        Uses PostgreSQL ON CONFLICT DO NOTHING to ensure idempotency and concurrency safety.
        """
        active_groups_result = await self.session.execute(
            select(SocialGroup.id, SocialGroup.name).where(
                SocialGroup.is_deleted.is_(False),
                SocialGroup.is_active.is_(True),
            )
        )
        active_groups = active_groups_result.all()
        if not active_groups:
            return

        active_group_ids = [row[0] for row in active_groups]
        existing_result = await self.session.execute(
            select(GroupPaymentObligation.group_id).where(
                GroupPaymentObligation.billing_period == period,
                GroupPaymentObligation.group_id.in_(active_group_ids),
            )
        )
        existing_group_ids = set(row[0] for row in existing_result.all())
        missing = [g for g in active_groups if g[0] not in existing_group_ids]
        if not missing:
            return

        missing_ids = [g[0] for g in missing]
        counts_map = await self.groups.get_eligible_member_counts(missing_ids)
        rate = Decimal(str(settings.group_member_rate or 100.00))

        records_to_insert = []
        for gid, gname in missing:
            count = counts_map.get(gid, 0)
            expected_amt = Decimal(count) * rate
            initial_status = (
                GroupObligationStatus.NOT_APPLICABLE.value
                if count == 0
                else GroupObligationStatus.UNPAID.value
            )
            records_to_insert.append(
                {
                    "group_id": gid,
                    "group_name": gname,
                    "billing_period": period,
                    "member_count_snapshot": count,
                    "rate_per_member": rate,
                    "expected_amount": expected_amt,
                    "collected_amount": Decimal("0.00"),
                    "pending_amount": expected_amt,
                    "status": initial_status,
                }
            )

        if records_to_insert:
            stmt = (
                pg_insert(GroupPaymentObligation)
                .values(records_to_insert)
                .on_conflict_do_nothing(index_elements=["group_id", "billing_period"])
            )
            await self.session.execute(stmt)
            await self.session.flush()

    async def get_or_create_group_obligation(
        self,
        group_id: uuid.UUID,
        billing_period: str | None = None,
    ) -> GroupPaymentObligation:
        """Fetch or create a group's payment obligation snapshot for the billing period.

        Member count snapshot and expected amount are recorded once and never silently altered.
        """
        period = billing_period or financial_year_for()
        obligation = await self.obligations.get_by_group_and_period(group_id, period)
        if obligation is not None:
            return obligation

        group = await self.groups.get_by_id(group_id)
        if group is None:
            raise NotFoundException("Group", str(group_id))

        # Calculate eligible members using distinct approved active members
        counts_map = await self.groups.get_eligible_member_counts([group_id])
        eligible_count = counts_map.get(group_id, 0)

        rate = Decimal(str(settings.group_member_rate or 100.00))
        expected = Decimal(eligible_count) * rate

        # Handle zero-member groups safely as NOT_APPLICABLE
        initial_status = (
            GroupObligationStatus.NOT_APPLICABLE.value
            if eligible_count == 0
            else GroupObligationStatus.UNPAID.value
        )

        stmt = (
            pg_insert(GroupPaymentObligation)
            .values(
                group_id=group_id,
                group_name=group.name,
                billing_period=period,
                member_count_snapshot=eligible_count,
                rate_per_member=rate,
                expected_amount=expected,
                collected_amount=Decimal("0.00"),
                pending_amount=expected,
                status=initial_status,
            )
            .on_conflict_do_nothing(index_elements=["group_id", "billing_period"])
        )
        await self.session.execute(stmt)
        await self.session.flush()

        obligation = await self.obligations.get_by_group_and_period(group_id, period)
        if obligation is None:
            raise NotFoundException("GroupPaymentObligation", f"{group_id}:{period}")
        return obligation

    async def get_payment_summary(
        self, billing_period: str | None = None
    ) -> PaymentSummaryOut:
        """Calculate global dashboard statistics from verified group payment obligations."""
        period = billing_period or financial_year_for()

        # Batch materialize any missing obligations safely
        await self._materialize_missing_obligations(period)

        # Aggregate totals across obligations for this period
        stats_stmt = select(
            func.coalesce(func.sum(GroupPaymentObligation.expected_amount), 0).label("expected"),
            func.coalesce(func.sum(GroupPaymentObligation.collected_amount), 0).label("collected"),
            func.coalesce(func.sum(GroupPaymentObligation.pending_amount), 0).label("outstanding"),
        ).where(GroupPaymentObligation.billing_period == period)

        stats_res = await self.session.execute(stats_stmt)
        expected, collected, outstanding = stats_res.one()

        # Count actual captured payment transactions
        tx_stmt = select(func.count(PaymentTransaction.id)).where(
            PaymentTransaction.status == PaymentStatus.SUCCESS.value
        )
        tx_count = (await self.session.execute(tx_stmt)).scalar_one()

        return PaymentSummaryOut(
            total_expected=float(expected),
            total_collected=float(collected),
            total_outstanding=float(outstanding),
            total_transactions=int(tx_count),
        )

    async def list_group_obligations(
        self,
        billing_period: str | None = None,
        search: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[GroupObligationOut], dict[str, Any]]:
        """Return paged group-wise payment obligations with collection metrics."""
        period = billing_period or financial_year_for()

        # Batch materialize any missing obligations safely
        await self._materialize_missing_obligations(period)

        offset = (page - 1) * page_size
        items, total = await self.obligations.list_for_period(
            period, search=search, limit=page_size, offset=offset
        )

        outputs = []
        for item in items:
            exp = float(item.expected_amount)
            col = float(item.collected_amount)
            pct = round((col / exp) * 100, 1) if exp > 0 else 0.0
            out = GroupObligationOut.model_validate(item)
            out.collection_percentage = pct
            if not out.due_date:
                out.due_date = "2027-03-31"
            outputs.append(out)

        pagination = {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size if page_size > 0 else 1,
        }
        return outputs, pagination

    async def get_group_obligation_detail(
        self, group_id: uuid.UUID, billing_period: str | None = None
    ) -> GroupPaymentDetailOut:
        """Fetch full group obligation ledger details and transaction history."""
        period = billing_period or financial_year_for()
        obligation = await self.get_or_create_group_obligation(group_id, period)

        exp = float(obligation.expected_amount)
        col = float(obligation.collected_amount)
        pct = round((col / exp) * 100, 1) if exp > 0 else 0.0

        obligation_out = GroupObligationOut.model_validate(obligation)
        obligation_out.collection_percentage = pct
        if not obligation_out.due_date:
            obligation_out.due_date = "2027-03-31"

        tx_list = await self.transactions.list_for_obligation(obligation.id)
        tx_payment_ids = list({t.payment_id for t in tx_list if t.payment_id})
        rc_map: dict[uuid.UUID, Receipt] = {}
        if tx_payment_ids:
            rc_res = await self.session.execute(
                select(Receipt).where(Receipt.payment_id.in_(tx_payment_ids))
            )
            for r in rc_res.scalars().all():
                rc_map[r.payment_id] = r

        tx_outs = []
        for t in tx_list:
            out = GroupPaymentTransactionOut.model_validate(t)
            rc = rc_map.get(t.payment_id)
            if rc:
                out.receipt_no = rc.receipt_number
                out.receipt_url = rc.download_url
            elif t.status == PaymentStatus.SUCCESS.value and t.payment_id:
                out.receipt_url = f"{settings.public_base_url.rstrip('/')}/api/v1/payments/{t.payment_id}/receipt/download"
            tx_outs.append(out)

        return GroupPaymentDetailOut(obligation=obligation_out, transactions=tx_outs)

    # ── WORKFLOW A: Super Admin Checkout ────────────────────────────────

    async def create_group_checkout_order(
        self,
        group_id: uuid.UUID,
        billing_period: str | None = None,
        amount: Decimal | float | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        user_id: uuid.UUID | None = None,
    ) -> GroupPaymentOrderCreateResponse:
        """Create a Razorpay order for Super Admin checkout for full or custom amount."""
        period = billing_period or financial_year_for()
        obligation = await self.get_or_create_group_obligation(group_id, period)

        # Lock the obligation row
        locked_obligation = await self.obligations.get_by_id_for_update(obligation.id)
        if locked_obligation is None:
            raise NotFoundException("GroupPaymentObligation", str(obligation.id))

        if locked_obligation.status == GroupObligationStatus.PAID.value or locked_obligation.pending_amount <= 0:
            raise BadRequestException("Group obligation is already fully paid.")

        if locked_obligation.status == GroupObligationStatus.NOT_APPLICABLE.value:
            raise BadRequestException("Group has 0 eligible members and cannot accept payments.")

        pending_amount = Decimal(str(locked_obligation.pending_amount))
        if amount is not None and Decimal(str(amount)) > 0:
            custom_amount = Decimal(str(amount)).quantize(Decimal("0.01"))
            if custom_amount > pending_amount:
                raise BadRequestException(f"Payment amount (₹{custom_amount}) cannot exceed pending amount (₹{pending_amount}).")
            amount_to_pay = custom_amount
        else:
            amount_to_pay = pending_amount
        receipt = f"JSSG-SA-{locked_obligation.group_id.hex[:6]}-{uuid.uuid4().hex[:6]}"

        razorpay_order = create_razorpay_order(
            amount=amount_to_pay,
            currency="INR",
            receipt=receipt,
            notes={
                "group_id": str(group_id),
                "obligation_id": str(locked_obligation.id),
                "workflow": PaymentWorkflow.SUPER_ADMIN_CHECKOUT.value,
            },
        )
        razorpay_order_id = razorpay_order["id"]

        payment = await self.payments.create(
            group_id=group_id,
            obligation_id=locked_obligation.id,
            order_id=razorpay_order_id,
            amount=amount_to_pay,
            currency="INR",
            status=PaymentStatus.PENDING.value,
            provider="razorpay",
            workflow=PaymentWorkflow.SUPER_ADMIN_CHECKOUT.value,
            provider_metadata=json.dumps(razorpay_order),
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
            created_by=user_id,
        )

        await self.transactions.create_for_payment(
            payment,
            transaction_type="ORDER_CREATED",
            status=PaymentStatus.PENDING.value,
            group_id=group_id,
            obligation_id=locked_obligation.id,
            razorpay_order_id=razorpay_order_id,
            amount=amount_to_pay,
            payment_method="checkout",
        )

        await self.audit.log(
            AuditAction.PAYMENT_CREATE,
            entity_type="payment",
            entity_id=payment.id,
            details={
                "order_id": razorpay_order_id,
                "group_id": str(group_id),
                "obligation_id": str(locked_obligation.id),
                "amount": str(amount_to_pay),
            },
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await self.session.flush()

        return GroupPaymentOrderCreateResponse(
            order_id=razorpay_order_id,
            razorpay_order_id=razorpay_order_id,
            razorpay_key_id=settings.razorpay_key_id,
            amount=float(amount_to_pay),
            currency="INR",
            group_id=group_id,
            group_name=locked_obligation.group_name,
            obligation_id=locked_obligation.id,
            status=PaymentStatus.PENDING.value,
        )

    async def verify_group_checkout_payment(
        self,
        group_id: uuid.UUID,
        *,
        razorpay_order_id: str,
        razorpay_payment_id: str,
        razorpay_signature: str,
        ip_address: str | None = None,
        user_agent: str | None = None,
        user_id: uuid.UUID | None = None,
    ) -> GroupPaymentDetailOut:
        """Verify Super Admin checkout response, capture payment via Razorpay API, and credit common ledger."""
        # 1. Signature verification
        is_valid = verify_razorpay_payment_signature(
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_signature=razorpay_signature,
        )
        if not is_valid:
            logger.warning(
                "Invalid checkout signature for order=%s payment=%s",
                razorpay_order_id,
                razorpay_payment_id,
            )
            raise BadRequestException("Invalid payment signature")

        # 2. Server-side payment verification directly with Razorpay API
        rz_payment = fetch_razorpay_payment(razorpay_payment_id)
        if rz_payment.get("status") != "captured":
            raise BadRequestException(
                f"Payment {razorpay_payment_id} is not captured on gateway (status: {rz_payment.get('status')})"
            )

        captured_amount = Decimal(str(rz_payment.get("amount", 0))) / Decimal(100)
        payment_method = rz_payment.get("method", "checkout")

        # 3. Find payment record and lock obligation row
        payment = await self.payments.get_by_order_id(razorpay_order_id)
        if payment is None:
            raise NotFoundException("Payment", razorpay_order_id)

        obligation = await self.obligations.get_by_id_for_update(payment.obligation_id)
        if obligation is None:
            raise NotFoundException("GroupPaymentObligation", str(payment.obligation_id))

        # 4. Strict idempotency check against duplicate crediting
        existing_tx = await self.transactions.get_by_razorpay_payment_id(razorpay_payment_id)
        if existing_tx is not None and existing_tx.status == PaymentStatus.SUCCESS.value:
            logger.info("Payment %s already verified and captured; returning existing ledger.", razorpay_payment_id)
            return await self.get_group_obligation_detail(group_id, obligation.billing_period)

        # 5. Update Payment record
        payment.status = PaymentStatus.SUCCESS.value
        payment.provider_reference = razorpay_payment_id
        payment.paid_at = datetime.now(UTC)
        payment.provider_metadata = json.dumps(rz_payment)

        # 6. Record PaymentTransaction
        await self.transactions.create_for_payment(
            payment,
            transaction_type="PAYMENT_CAPTURED",
            status=PaymentStatus.SUCCESS.value,
            group_id=group_id,
            obligation_id=obligation.id,
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            provider_transaction_id=razorpay_payment_id,
            payment_method=payment_method,
            amount=captured_amount,
            paid_at=datetime.now(UTC),
            gateway_response=json.dumps(rz_payment),
        )

        # 7. Atomically recalculate ledger from distinct captured transactions
        await self._recalculate_obligation_ledger(obligation)

        await self.audit.log(
            AuditAction.PAYMENT_VERIFY,
            entity_type="payment",
            entity_id=payment.id,
            details={
                "order_id": razorpay_order_id,
                "razorpay_payment_id": razorpay_payment_id,
                "amount": str(captured_amount),
                "status": obligation.status,
            },
            ip_address=ip_address,
            user_agent=user_agent,
        )

        receipt = None
        try:
            receipt = await self.receipt_service.get_or_create_receipt(payment)
        except Exception as exc:
            logger.warning("Failed to generate receipt for checkout payment %s: %s", payment.id, exc)

        receipt_no = receipt.receipt_number if receipt else razorpay_payment_id

        try:
            from app.services.notification_service import create_payment_notification

            await create_payment_notification(
                self.session,
                category="group_payment",
                amount=captured_amount,
                group_id=group_id,
                group_name=obligation.group_name or f"Group {group_id}",
                receipt_no=receipt_no,
                transaction_id=razorpay_payment_id,
                order_id=razorpay_order_id,
                recipient_id=user_id,
                payment_id=payment.id,
                link="/admin/payments",
            )
        except Exception as exc:
            logger.warning("Failed to create group checkout notification: %s", exc)

        await self.session.flush()
        return await self.get_group_obligation_detail(group_id, obligation.billing_period)

    # ── WORKFLOW B: Group Admin Payment Link ────────────────────────────

    async def create_group_payment_link(
        self,
        group_id: uuid.UUID,
        billing_period: str | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        user_id: uuid.UUID | None = None,
    ) -> GroupPaymentLinkResponse:
        """Generate a Razorpay Payment Link for the group's current outstanding balance."""
        period = billing_period or financial_year_for()
        obligation = await self.get_or_create_group_obligation(group_id, period)

        locked_obligation = await self.obligations.get_by_id_for_update(obligation.id)
        if locked_obligation is None:
            raise NotFoundException("GroupPaymentObligation", str(obligation.id))

        if locked_obligation.status == GroupObligationStatus.PAID.value or locked_obligation.pending_amount <= 0:
            raise BadRequestException("Group obligation is already fully paid.")

        if locked_obligation.status == GroupObligationStatus.NOT_APPLICABLE.value:
            raise BadRequestException("Group has 0 eligible members and cannot accept payments.")

        # Single active link policy: Inspect and cancel prior active link if unpaid
        if locked_obligation.active_payment_link_id:
            try:
                prior_link = fetch_razorpay_payment_link(locked_obligation.active_payment_link_id)
                if prior_link.get("status") in ("created", "issued"):
                    cancel_razorpay_payment_link(locked_obligation.active_payment_link_id)
            except Exception as e:
                logger.warning("Could not check/cancel prior payment link %s: %s", locked_obligation.active_payment_link_id, e)

        amount_to_pay = Decimal(str(locked_obligation.pending_amount))
        group = await self.groups.get_by_id(group_id)

        customer = {}
        if group:
            if group.contact_name:
                customer["name"] = group.contact_name
            if group.contact_phone:
                customer["contact"] = group.contact_phone
            if group.contact_email:
                customer["email"] = group.contact_email

        link_response = create_razorpay_payment_link(
            amount=amount_to_pay,
            currency="INR",
            description=f"JSSG Annual Contribution - {locked_obligation.group_name}",
            customer=customer if customer else None,
            notes={
                "group_id": str(group_id),
                "obligation_id": str(locked_obligation.id),
                "billing_period": period,
                "workflow": PaymentWorkflow.GROUP_ADMIN_PAYMENT_LINK.value,
            },
        )

        payment_link_id = link_response["id"]
        short_url = link_response["short_url"]

        # Update obligation active link
        locked_obligation.active_payment_link_id = payment_link_id
        locked_obligation.active_payment_link_url = short_url

        # Persist internal payment record
        payment = await self.payments.create(
            group_id=group_id,
            obligation_id=locked_obligation.id,
            order_id=f"plink-{payment_link_id}",
            payment_link_id=payment_link_id,
            amount=amount_to_pay,
            currency="INR",
            status=PaymentStatus.PENDING.value,
            provider="razorpay",
            workflow=PaymentWorkflow.GROUP_ADMIN_PAYMENT_LINK.value,
            provider_metadata=json.dumps(link_response),
            expires_at=datetime.now(UTC) + timedelta(days=7),
            created_by=user_id,
        )

        await self.transactions.create_for_payment(
            payment,
            transaction_type="LINK_CREATED",
            status=PaymentStatus.PENDING.value,
            group_id=group_id,
            obligation_id=locked_obligation.id,
            razorpay_payment_link_id=payment_link_id,
            amount=amount_to_pay,
            payment_method="payment_link",
        )

        await self.audit.log(
            AuditAction.PAYMENT_CREATE,
            entity_type="payment",
            entity_id=payment.id,
            details={
                "payment_link_id": payment_link_id,
                "short_url": short_url,
                "group_id": str(group_id),
                "obligation_id": str(locked_obligation.id),
                "amount": str(amount_to_pay),
            },
            ip_address=ip_address,
            user_agent=user_agent,
        )

        await self.session.flush()

        return GroupPaymentLinkResponse(
            payment_link_id=payment_link_id,
            short_url=short_url,
            amount=float(amount_to_pay),
            currency="INR",
            group_id=group_id,
            group_name=locked_obligation.group_name,
            obligation_id=locked_obligation.id,
            status="created",
        )

    # ── Webhook Handler ─────────────────────────────────────────────────

    async def handle_webhook(self, *, body: bytes, signature: str) -> dict:
        """Process incoming Razorpay webhook events with strict deduplication and API verification."""
        if not verify_razorpay_webhook_signature(body, signature):
            raise BadRequestException("Invalid webhook signature")

        payload = json.loads(body)
        event = payload.get("event", "")
        event_id = payload.get("event_id") or payload.get("id") or f"evt_{uuid.uuid4().hex[:12]}"

        logger.info("Razorpay webhook received: event=%s, event_id=%s", event, event_id)

        # 1. Strict event deduplication
        existing_event = await self.webhook_events.get_by_event_id(event_id)
        if existing_event is not None and existing_event.status == "PROCESSED":
            logger.info("Webhook event %s already processed; skipping.", event_id)
            return {"event": event, "status": "already_processed"}

        payment_id: str | None = None
        order_id: str | None = None
        payment_link_id: str | None = None

        try:
            if event == "payment.captured":
                payment_id, order_id = await self._handle_payment_captured(payload)
            elif event in ("payment_link.paid", "payment_link.partially_paid"):
                payment_link_id, payment_id = await self._handle_payment_link_paid(payload)
            elif event in ("payment_link.cancelled", "payment_link.expired"):
                payment_link_id = await self._handle_payment_link_closed(payload)
            elif event == "order.paid":
                order_id = await self._handle_order_paid(payload)
            elif event == "payment.failed":
                payment_id, order_id = await self._handle_payment_failed(payload)
            else:
                logger.info("Ignoring unhandled webhook event: %s", event)

            # Record successfully processed event
            if existing_event is not None:
                existing_event.status = "PROCESSED"
                existing_event.raw_payload = body.decode("utf-8", errors="ignore")
            else:
                await self.webhook_events.create(
                    event_id=event_id,
                    event_type=event,
                    payment_id=payment_id,
                    order_id=order_id,
                    payment_link_id=payment_link_id,
                    status="PROCESSED",
                    raw_payload=body.decode("utf-8", errors="ignore"),
                )
            await self.session.flush()
        except Exception as exc:
            logger.exception("Error processing webhook event %s: %s", event_id, exc)
            if existing_event is None:
                await self.webhook_events.create(
                    event_id=event_id,
                    event_type=event,
                    payment_id=payment_id,
                    order_id=order_id,
                    payment_link_id=payment_link_id,
                    status="FAILED",
                    raw_payload=body.decode("utf-8", errors="ignore"),
                )
                await self.session.flush()
            raise

        return {"event": event, "status": "processed"}

    async def _handle_payment_captured(self, payload: dict) -> tuple[str | None, str | None]:
        """Handle ``payment.captured`` event – verify status via Razorpay API and update ledger."""
        entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
        razorpay_order_id = entity.get("order_id")
        razorpay_payment_id = entity.get("id")
        notes = entity.get("notes", {}) or {}

        if not razorpay_payment_id:
            logger.warning("payment.captured webhook missing payment id")
            return None, None

        # Verify payment status and amount with Razorpay API
        rz_payment = fetch_razorpay_payment(razorpay_payment_id)
        if rz_payment.get("status") != "captured":
            logger.warning("payment.captured webhook: payment %s not captured on gateway", razorpay_payment_id)
            return razorpay_payment_id, razorpay_order_id

        captured_amount = Decimal(str(rz_payment.get("amount", 0))) / Decimal(100)
        payment_method = rz_payment.get("method", "webhook")

        # Resolve obligation
        obligation: GroupPaymentObligation | None = None
        obligation_id_str = notes.get("obligation_id")
        if obligation_id_str:
            try:
                obligation = await self.obligations.get_by_id_for_update(uuid.UUID(obligation_id_str))
            except Exception:
                obligation = None

        payment: Payment | None = None
        if razorpay_order_id:
            payment = await self.payments.get_by_order_id(razorpay_order_id)
            if payment and not obligation and payment.obligation_id:
                obligation = await self.obligations.get_by_id_for_update(payment.obligation_id)

        # Idempotency check against double counting
        existing_tx = await self.transactions.get_by_razorpay_payment_id(razorpay_payment_id)
        if existing_tx is not None and existing_tx.status == PaymentStatus.SUCCESS.value:
            logger.info("Webhook payment %s already processed; skipping ledger update.", razorpay_payment_id)
            return razorpay_payment_id, razorpay_order_id

        # Update or create payment row
        if payment is None:
            group_id = obligation.group_id if obligation else None
            payment = await self.payments.create(
                group_id=group_id,
                obligation_id=obligation.id if obligation else None,
                order_id=razorpay_order_id or f"direct-{razorpay_payment_id}",
                amount=captured_amount,
                currency="INR",
                status=PaymentStatus.SUCCESS.value,
                provider="razorpay",
                provider_reference=razorpay_payment_id,
                paid_at=datetime.now(UTC),
                provider_metadata=json.dumps(rz_payment),
            )
        else:
            payment.status = PaymentStatus.SUCCESS.value
            payment.provider_reference = razorpay_payment_id
            payment.paid_at = datetime.now(UTC)
            try:
                current_meta = (
                    json.loads(payment.provider_metadata)
                    if isinstance(payment.provider_metadata, str)
                    else dict(payment.provider_metadata or {})
                )
            except Exception:
                current_meta = {}
            current_meta["razorpay_payment"] = rz_payment
            rz_notes = rz_payment.get("notes") or {}
            if not current_meta.get("donor_name") and rz_notes.get("donor_name"):
                current_meta["donor_name"] = rz_notes.get("donor_name")
            if not current_meta.get("donor_phone") and rz_notes.get("donor_phone"):
                current_meta["donor_phone"] = rz_notes.get("donor_phone")
            payment.provider_metadata = json.dumps(current_meta)

        # Record payment transaction
        await self.transactions.create_for_payment(
            payment,
            transaction_type="WEBHOOK_CAPTURED",
            status=PaymentStatus.SUCCESS.value,
            group_id=obligation.group_id if obligation else payment.group_id,
            obligation_id=obligation.id if obligation else payment.obligation_id,
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            provider_transaction_id=razorpay_payment_id,
            payment_method=payment_method,
            amount=captured_amount,
            paid_at=datetime.now(UTC),
            raw_response=json.dumps(payload),
        )

        if obligation is not None:
            await self._recalculate_obligation_ledger(obligation)

        # Mark fee as paid if fee_id is linked
        if payment.fee_id is not None:
            res = await self.session.execute(select(Fee).where(Fee.id == payment.fee_id))
            fee = res.scalar_one_or_none()
            if fee:
                fee.status = FeeStatus.PAID.value

        if payment.workflow == PaymentWorkflow.MEMBER_CONTRIBUTION.value:
            try:
                current_meta = {}
                if payment.provider_metadata:
                    try:
                        current_meta = (
                            json.loads(payment.provider_metadata)
                            if isinstance(payment.provider_metadata, str)
                            else dict(payment.provider_metadata or {})
                        )
                    except Exception:
                        current_meta = {}

                donor_name = current_meta.get("donor_name")
                donor_phone = current_meta.get("donor_phone")
                purpose = current_meta.get("purpose")
                donor_user_id = None
                if current_meta.get("donor_user_id"):
                    try:
                        donor_user_id = uuid.UUID(str(current_meta.get("donor_user_id")))
                    except Exception:
                        pass

                resolved_name, resolved_phone, member = await self._resolve_user_or_member_identity(
                    user_id=donor_user_id,
                    custom_name=donor_name,
                    custom_phone=donor_phone,
                    member_id=payment.member_id,
                )
                if not payment.member_id and member:
                    payment.member_id = member.id
                if not payment.group_id and member and member.group_id:
                    payment.group_id = member.group_id

                receipt = await self.receipt_service.get_or_create_receipt(
                    payment,
                    donor_name=resolved_name,
                    donor_phone=resolved_phone,
                    purpose=purpose,
                )

                n_check = await self.session.execute(
                    select(Notification.id).where(
                        Notification.entity_id == payment.id,
                        Notification.notification_type == "CONTRIBUTION",
                    ).limit(1)
                )
                if n_check.scalar_one_or_none() is None:
                    from app.services.notification_service import create_payment_notification

                    group_name = None
                    if payment.group_id:
                        grp = await self.groups.get_by_id(payment.group_id)
                        if grp:
                            group_name = grp.name
                    member_user_id = donor_user_id or (member.user_id if member else None)
                    await create_payment_notification(
                        self.session,
                        category="contribution",
                        amount=captured_amount,
                        group_id=payment.group_id,
                        donor_name=resolved_name,
                        group_name=group_name,
                        purpose=purpose or "Voluntary Contribution",
                        receipt_no=receipt.receipt_number if receipt else razorpay_payment_id,
                        transaction_id=razorpay_payment_id,
                        order_id=razorpay_order_id,
                        recipient_id=member_user_id,
                        payment_id=payment.id,
                        sent_at=datetime.now(UTC),
                        link="/admin/contributions",
                    )
            except Exception as exc:
                logger.warning("Failed to complete contribution in webhook: %s", exc)
        elif payment.workflow in (
            PaymentWorkflow.GUEST_ADVERTISEMENT.value,
            PaymentWorkflow.ADVERTISEMENT_SUBSCRIPTION.value,
        ) or notes.get("workflow") in (
            PaymentWorkflow.GUEST_ADVERTISEMENT.value,
            PaymentWorkflow.ADVERTISEMENT_SUBSCRIPTION.value,
        ):
            await self._complete_guest_ad_from_webhook(
                payment,
                razorpay_order_id=razorpay_order_id or payment.order_id,
                razorpay_payment_id=razorpay_payment_id,
                payment_method=payment_method,
                gateway_response=rz_payment,
                notes=notes,
            )
        else:
            try:
                await self.receipt_service.get_or_create_receipt(payment)
            except Exception as exc:
                logger.warning("Failed to generate receipt on webhook capture: %s", exc)

        await self.session.flush()
        return razorpay_payment_id, razorpay_order_id

    async def _handle_payment_link_paid(self, payload: dict) -> tuple[str | None, str | None]:
        """Handle ``payment_link.paid`` / ``payment_link.partially_paid`` events."""
        plink_entity = payload.get("payload", {}).get("payment_link", {}).get("entity", {})
        payment_entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
        payment_link_id = plink_entity.get("id")
        razorpay_payment_id = payment_entity.get("id")
        notes = plink_entity.get("notes", {}) or {}

        if not payment_link_id:
            return None, None

        obligation: GroupPaymentObligation | None = None
        obligation_id_str = notes.get("obligation_id")
        if obligation_id_str:
            try:
                obligation = await self.obligations.get_by_id_for_update(uuid.UUID(obligation_id_str))
            except Exception:
                obligation = None

        if not obligation:
            obligation = await self.obligations.get_by_payment_link_id_for_update(payment_link_id)

        # If payment entity is included, process the capture directly
        if razorpay_payment_id:
            rz_payment = fetch_razorpay_payment(razorpay_payment_id)
            if rz_payment.get("status") == "captured":
                captured_amount = Decimal(str(rz_payment.get("amount", 0))) / Decimal(100)
                payment_method = rz_payment.get("method", "payment_link")

                existing_tx = await self.transactions.get_by_razorpay_payment_id(razorpay_payment_id)
                if existing_tx is None or existing_tx.status != PaymentStatus.SUCCESS.value:
                    payment = await self.payments.get_by_payment_link_id(payment_link_id)
                    if payment is None:
                        payment = await self.payments.create(
                            group_id=obligation.group_id if obligation else None,
                            obligation_id=obligation.id if obligation else None,
                            order_id=f"plink-{payment_link_id}-{razorpay_payment_id}",
                            payment_link_id=payment_link_id,
                            amount=captured_amount,
                            currency="INR",
                            status=PaymentStatus.SUCCESS.value,
                            provider="razorpay",
                            workflow=PaymentWorkflow.GROUP_ADMIN_PAYMENT_LINK.value,
                            provider_reference=razorpay_payment_id,
                            paid_at=datetime.now(UTC),
                            provider_metadata=json.dumps(rz_payment),
                        )
                    else:
                        payment.status = PaymentStatus.SUCCESS.value
                        payment.provider_reference = razorpay_payment_id
                        payment.paid_at = datetime.now(UTC)

                    await self.transactions.create_for_payment(
                        payment,
                        transaction_type="PAYMENT_LINK_CAPTURED",
                        status=PaymentStatus.SUCCESS.value,
                        group_id=obligation.group_id if obligation else None,
                        obligation_id=obligation.id if obligation else None,
                        razorpay_payment_id=razorpay_payment_id,
                        razorpay_payment_link_id=payment_link_id,
                        provider_transaction_id=razorpay_payment_id,
                        payment_method=payment_method,
                        amount=captured_amount,
                        paid_at=datetime.now(UTC),
                        raw_response=json.dumps(payload),
                    )
                    try:
                        await self.receipt_service.get_or_create_receipt(payment)
                    except Exception as exc:
                        logger.warning("Failed to generate payment link receipt: %s", exc)

        if obligation is not None:
            await self._recalculate_obligation_ledger(obligation)
            # If obligation is paid, clear the active link
            if obligation.status == GroupObligationStatus.PAID.value:
                obligation.active_payment_link_id = None
                obligation.active_payment_link_url = None

        await self.session.flush()
        return payment_link_id, razorpay_payment_id

    async def _handle_payment_link_closed(self, payload: dict) -> str | None:
        """Clear active payment link on cancellation or expiry."""
        plink_entity = payload.get("payload", {}).get("payment_link", {}).get("entity", {})
        payment_link_id = plink_entity.get("id")
        if not payment_link_id:
            return None

        obligation = await self.obligations.get_by_payment_link_id_for_update(payment_link_id)
        if obligation and obligation.active_payment_link_id == payment_link_id:
            obligation.active_payment_link_id = None
            obligation.active_payment_link_url = None
            await self.session.flush()

        return payment_link_id

    async def _complete_guest_ad_from_webhook(
        self,
        payment: Payment,
        *,
        razorpay_order_id: str | None,
        razorpay_payment_id: str | None,
        payment_method: str | None = None,
        gateway_response: dict | None = None,
        notes: dict | None = None,
    ) -> None:
        """Finalize Guest Advertisement payment from a Razorpay webhook safely."""
        try:
            from app.models.advertisement import Advertisement
            from app.services.advertisement_service import AdvertisementService

            ad_id_str = (notes or {}).get("advertisement_id")
            if not ad_id_str and payment.provider_metadata:
                try:
                    meta = (
                        json.loads(payment.provider_metadata)
                        if isinstance(payment.provider_metadata, str)
                        else dict(payment.provider_metadata or {})
                    )
                    ad_id_str = meta.get("advertisement_id")
                except Exception:
                    ad_id_str = None

            ad: Advertisement | None = None
            if ad_id_str:
                try:
                    ad = await self.session.get(Advertisement, uuid.UUID(str(ad_id_str)))
                except Exception:
                    ad = None
            if ad is None:
                res = await self.session.execute(
                    select(Advertisement).where(Advertisement.payment_id == payment.id)
                )
                ad = res.scalar_one_or_none()

            if payment.status == PaymentStatus.CANCELLED.value:
                return

            if ad is not None and not ad.is_deleted:
                await AdvertisementService(self.session).complete_guest_ad_payment(
                    ad=ad,
                    payment=payment,
                    razorpay_order_id=razorpay_order_id or payment.order_id,
                    razorpay_payment_id=razorpay_payment_id or payment.provider_reference or payment.order_id,
                    payment_method=payment_method,
                    gateway_response=gateway_response,
                )
        except Exception as exc:
            logger.warning("Failed to complete guest ad in webhook: %s", exc)

    async def _handle_order_paid(self, payload: dict) -> str | None:
        """Handle ``order.paid`` backup event."""
        order_entity = payload.get("payload", {}).get("order", {}).get("entity", {})
        razorpay_order_id = order_entity.get("id")
        if not razorpay_order_id:
            return None

        payment = await self.payments.get_by_order_id(razorpay_order_id)
        if payment and payment.status == PaymentStatus.PENDING.value:
            payment.status = PaymentStatus.SUCCESS.value
            payment.paid_at = datetime.now(UTC)
            if payment.obligation_id:
                obligation = await self.obligations.get_by_id_for_update(payment.obligation_id)
                if obligation:
                    await self._recalculate_obligation_ledger(obligation)
            if payment.workflow in (
                PaymentWorkflow.GUEST_ADVERTISEMENT.value,
                PaymentWorkflow.ADVERTISEMENT_SUBSCRIPTION.value,
            ):
                await self._complete_guest_ad_from_webhook(
                    payment,
                    razorpay_order_id=razorpay_order_id,
                    razorpay_payment_id=payment.provider_reference,
                    notes=order_entity.get("notes") or {},
                )
            await self.session.flush()

        return razorpay_order_id

    async def _handle_payment_failed(self, payload: dict) -> tuple[str | None, str | None]:
        """Handle ``payment.failed`` event."""
        payment_entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
        razorpay_order_id = payment_entity.get("order_id")
        razorpay_payment_id = payment_entity.get("id")

        if razorpay_order_id:
            payment = await self.payments.get_by_order_id(razorpay_order_id)
            if payment and payment.status == PaymentStatus.PENDING.value:
                payment.status = PaymentStatus.FAILED.value
                payment.provider_reference = razorpay_payment_id
                await self.transactions.create_for_payment(
                    payment,
                    transaction_type="WEBHOOK_FAILED",
                    status=PaymentStatus.FAILED.value,
                    group_id=payment.group_id,
                    obligation_id=payment.obligation_id,
                    razorpay_order_id=razorpay_order_id,
                    razorpay_payment_id=razorpay_payment_id,
                    provider_transaction_id=razorpay_payment_id,
                    amount=payment.amount,
                    raw_response=json.dumps(payload),
                )
                if payment.workflow in (
                    PaymentWorkflow.GUEST_ADVERTISEMENT.value,
                    PaymentWorkflow.ADVERTISEMENT_SUBSCRIPTION.value,
                ):
                    from app.models.advertisement import Advertisement

                    res = await self.session.execute(
                        select(Advertisement).where(Advertisement.payment_id == payment.id)
                    )
                    ad = res.scalar_one_or_none()
                    if ad is not None and (ad.payment_status or "").upper() != "PAID":
                        ad.payment_status = PaymentStatus.FAILED.value
                await self.session.flush()

        return razorpay_payment_id, razorpay_order_id

    # ── Concurrency & Ledger Calculation Helper ─────────────────────────

    async def _recalculate_obligation_ledger(self, obligation: GroupPaymentObligation) -> None:
        """Recalculate collected and pending amounts from distinct verified captured transactions.

        Handles overpayments safely by setting status to OVERPAID_REVIEW without discarding transactions.
        """
        stmt = select(
            func.coalesce(func.sum(PaymentTransaction.amount), 0)
        ).where(
            PaymentTransaction.obligation_id == obligation.id,
            PaymentTransaction.status == PaymentStatus.SUCCESS.value,
        )
        total_collected = (await self.session.execute(stmt)).scalar_one()
        obligation.collected_amount = Decimal(str(total_collected))

        expected = Decimal(str(obligation.expected_amount))
        collected = Decimal(str(obligation.collected_amount))

        if obligation.member_count_snapshot == 0:
            obligation.status = GroupObligationStatus.NOT_APPLICABLE.value
            obligation.pending_amount = Decimal("0.00")
        elif collected >= expected:
            obligation.pending_amount = Decimal("0.00")
            if collected > expected:
                obligation.status = GroupObligationStatus.OVERPAID_REVIEW.value
                logger.warning(
                    "Obligation %s OVERPAID: expected=₹%s, collected=₹%s",
                    obligation.id,
                    expected,
                    collected,
                )
            else:
                obligation.status = GroupObligationStatus.PAID.value
        elif collected > 0:
            obligation.pending_amount = max(expected - collected, Decimal("0.00"))
            obligation.status = GroupObligationStatus.PARTIAL.value
        else:
            obligation.pending_amount = expected
            obligation.status = GroupObligationStatus.UNPAID.value

        obligation.updated_at = datetime.now(UTC)

    # ── Payment Module Settings ─────────────────────────────────────────

    async def get_payment_settings(self) -> dict[str, Any]:
        """Fetch global payment module settings from app_settings or fallback defaults."""
        from sqlalchemy import text
        stmt = text("SELECT value FROM app_settings WHERE key = 'payment_settings' LIMIT 1;")
        res = await self.session.execute(stmt)
        row = res.scalar_one_or_none()
        defaults: dict[str, Any] = {
            "rate_per_member": float(settings.group_member_rate or 100.0),
            "billing_period": financial_year_for(),
            "due_date": "2027-03-31",
            "late_fee": 0.0,
            "allow_partial_payments": True,
            "min_partial_amount": 100.0,
            "payment_gateway": "Razorpay",
            "razorpay_key_id": settings.razorpay_key_id,
            "allowed_payment_methods": ["UPI", "Net Banking", "Debit/Credit Card"],
        }
        if row:
            if isinstance(row, dict):
                defaults.update(row)
            elif isinstance(row, str):
                import json
                try:
                    defaults.update(json.loads(row))
                except Exception:
                    pass
        if settings.razorpay_key_id:
            defaults["razorpay_key_id"] = settings.razorpay_key_id
        return defaults

    async def update_payment_settings(self, new_settings: dict[str, Any]) -> dict[str, Any]:
        """Update payment module settings, and optionally apply to existing obligations."""
        from sqlalchemy import text
        from datetime import date
        import json
        current = await self.get_payment_settings()
        # Default apply_to_existing_obligations to True so that updating the rate or due date
        # immediately recalculates the group obligations for the active billing period.
        apply_existing = new_settings.pop("apply_to_existing_obligations", True)
        if apply_existing is None:
            apply_existing = True
        current.update(new_settings)

        stmt = text("""
            INSERT INTO app_settings (key, value, updated_at)
            VALUES ('payment_settings', CAST(:val AS jsonb), now())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now();
        """)
        await self.session.execute(stmt, {"val": json.dumps(current)})

        if apply_existing:
            period = current.get("billing_period") or financial_year_for()
            due_date_raw = current.get("due_date", "2027-03-31")
            if isinstance(due_date_raw, str):
                try:
                    due_date_obj = date.fromisoformat(due_date_raw.strip())
                except Exception:
                    due_date_obj = date(2027, 3, 31)
            elif isinstance(due_date_raw, date):
                due_date_obj = due_date_raw
            else:
                due_date_obj = date(2027, 3, 31)

            new_rate = Decimal(str(current.get("rate_per_member", 100.0)))

            update_stmt = text("""
                UPDATE group_payment_obligations
                SET due_date = :due_date,
                    rate_per_member = CAST(:rate AS numeric),
                    expected_amount = member_count_snapshot * CAST(:rate AS numeric),
                    pending_amount = GREATEST(0, (member_count_snapshot * CAST(:rate AS numeric)) - collected_amount),
                    status = CASE 
                        WHEN member_count_snapshot = 0 THEN 'NOT_APPLICABLE'
                        WHEN collected_amount >= (member_count_snapshot * CAST(:rate AS numeric)) THEN 'PAID'
                        WHEN collected_amount > 0 THEN 'PARTIAL'
                        ELSE 'UNPAID'
                    END,
                    updated_at = now()
                WHERE billing_period = :period;
            """)
            await self.session.execute(update_stmt, {
                "due_date": due_date_obj,
                "rate": new_rate,
                "period": period,
            })

        await self.session.commit()
        return current

    # ── Legacy Individual Payment Methods ────────────────────────────────

    async def create_order(
        self,
        *,
        member_id: uuid.UUID | None,
        fee_id: uuid.UUID | None,
        amount: Decimal,
        currency: str = "INR",
        ip_address: str | None = None,
        user_agent: str | None = None,
        user_id: uuid.UUID | None = None,
    ) -> Payment:
        if member_id is not None:
            res = await self.session.execute(select(Member).where(Member.id == member_id))
            if res.scalar_one_or_none() is None:
                raise NotFoundException("Member", str(member_id))

        if fee_id is not None:
            res = await self.session.execute(select(Fee).where(Fee.id == fee_id))
            if res.scalar_one_or_none() is None:
                raise NotFoundException("Fee", str(fee_id))

        receipt = f"JSSG-{uuid.uuid4().hex.upper()[:16]}"
        razorpay_order = create_razorpay_order(
            amount=amount,
            currency=currency,
            receipt=receipt,
            notes={
                "member_id": str(member_id) if member_id else "",
                "fee_id": str(fee_id) if fee_id else "",
            },
        )
        razorpay_order_id = razorpay_order["id"]

        payment = await self.payments.create(
            member_id=member_id,
            fee_id=fee_id,
            order_id=razorpay_order_id,
            amount=amount,
            currency=currency,
            status=PaymentStatus.PENDING.value,
            provider="razorpay",
            provider_metadata=json.dumps(razorpay_order),
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
            created_by=user_id,
        )
        await self.transactions.create_for_payment(
            payment, transaction_type="ORDER_CREATED", status="PENDING"
        )
        await self.audit.log(
            AuditAction.PAYMENT_CREATE,
            entity_type="payment",
            entity_id=payment.id,
            details={"order_id": razorpay_order_id, "amount": str(amount)},
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await self.session.flush()
        return payment

    async def verify_payment(
        self,
        *,
        razorpay_order_id: str,
        razorpay_payment_id: str,
        razorpay_signature: str,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> Payment:
        payment = await self.payments.get_by_order_id(razorpay_order_id)
        if payment is None:
            raise NotFoundException("Payment", razorpay_order_id)

        if payment.status != PaymentStatus.PENDING.value:
            raise BadRequestException(f"Cannot verify a {payment.status} payment")

        is_valid = verify_razorpay_payment_signature(
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_signature=razorpay_signature,
        )

        if is_valid:
            payment.status = PaymentStatus.SUCCESS.value
            payment.provider_reference = razorpay_payment_id
            payment.paid_at = datetime.now(UTC)
            try:
                rz_payment = fetch_razorpay_payment(razorpay_payment_id)
                payment.provider_metadata = json.dumps(rz_payment)
            except Exception:
                logger.exception("Failed to fetch Razorpay details for %s", razorpay_payment_id)

            if payment.fee_id is not None:
                res = await self.session.execute(select(Fee).where(Fee.id == payment.fee_id))
                fee = res.scalar_one_or_none()
                if fee is not None:
                    fee.status = FeeStatus.PAID.value

            final_status = PaymentStatus.SUCCESS
        else:
            payment.status = PaymentStatus.FAILED.value
            final_status = PaymentStatus.FAILED

        await self.transactions.create_for_payment(
            payment,
            transaction_type="PAYMENT_VERIFY",
            status=final_status.value,
            provider_transaction_id=razorpay_payment_id,
            amount=payment.amount,
        )
        await self.audit.log(
            AuditAction.PAYMENT_VERIFY,
            entity_type="payment",
            entity_id=payment.id,
            details={"order_id": razorpay_order_id, "signature_valid": is_valid},
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await self.session.flush()
        await self.session.refresh(payment)
        return payment

    # ── Flutter Group Fee Payment Flow ────────────────────────────────────

    async def get_group_fee_status(
        self,
        group_id: uuid.UUID,
        user: Any,
        billing_period: str | None = None,
    ) -> dict[str, Any]:
        """Fetch group fee status & calculation for the Flutter app.

        Returns fee breakdown (members × rate), payment status, and whether
        the current authenticated user is an admin of this group.
        """
        from app.core.constants import RoleName, resolve_role_name
        from app.schemas.group_fee import GroupFeeStatusResponse

        period = billing_period or financial_year_for()

        # Fetch group
        group = await self.groups.get_by_id(group_id)
        if group is None:
            raise NotFoundException("Group", str(group_id))

        # Determine if user is an admin of this specific group
        is_admin = False
        if user and user.role:
            role = resolve_role_name(user.role.name)
            if role == RoleName.SUPER_ADMIN:
                is_admin = True
            elif role == RoleName.GROUP_ADMIN and user.group_id == group_id:
                is_admin = True

        # Get or create the obligation (contains member count, rate, amounts)
        obligation = await self.get_or_create_group_obligation(group_id, period)

        # Try to find the fee record for this group and period
        fee_result = await self.session.execute(
            select(Fee).where(
                Fee.group_id == group_id,
                Fee.financial_year == period,
                Fee.is_deleted.is_(False),
            ).order_by(Fee.due_date.desc()).limit(1)
        )
        fee = fee_result.scalar_one_or_none()

        # Map obligation status to a simpler fee status for the app
        status_map = {
            GroupObligationStatus.UNPAID.value: "PENDING",
            GroupObligationStatus.PARTIAL.value: "PENDING",
            GroupObligationStatus.PAID.value: "PAID",
            GroupObligationStatus.NOT_APPLICABLE.value: "PAID",
            GroupObligationStatus.OVERPAID_REVIEW.value: "PAID",
        }
        fee_status = status_map.get(obligation.status, "PENDING")

        # If fee exists and has a due date, check for overdue
        due_date_str: str | None = None
        if fee and fee.due_date:
            due_date_str = format_to_dd_mm_yyyy(fee.due_date)
            from datetime import date as date_type
            if fee_status == "PENDING" and fee.due_date < date_type.today():
                fee_status = "OVERDUE"

        response = GroupFeeStatusResponse(
            fee_id=fee.id if fee else None,
            obligation_id=obligation.id,
            group_id=group_id,
            group_name=group.name,
            financial_year=period,
            fee_per_member=float(obligation.rate_per_member),
            active_member_count=obligation.member_count_snapshot,
            total_amount=float(obligation.expected_amount),
            collected_amount=float(obligation.collected_amount),
            pending_amount=float(obligation.pending_amount),
            due_date=due_date_str,
            status=fee_status,
            is_admin=is_admin,
            currency="INR",
        )
        return response.model_dump(mode="json")

    async def create_group_fee_order(
        self,
        *,
        group_id: uuid.UUID,
        fee_id: uuid.UUID | None = None,
        user: Any,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        """Create a Razorpay order for group fee payment (Flutter app flow).

        Security invariants:
        - Only verified Group Admins of this specific group (or Super Admin) can create orders.
        - Amount is ALWAYS calculated server-side (never from client).
        - Only razorpay_key_id (public key) is returned, never the secret.
        """
        from app.core.constants import RoleName, resolve_role_name
        from app.schemas.group_fee import GroupFeeOrderResponse

        # 1. Verify admin access
        if not user or not user.role:
            raise ForbiddenException("Authentication required")
        role = resolve_role_name(user.role.name)
        if role == RoleName.GROUP_ADMIN:
            if user.group_id != group_id:
                raise ForbiddenException("You are not an admin of this group")
        elif role != RoleName.SUPER_ADMIN:
            raise ForbiddenException("Only Group Admins or Super Admins can initiate payments")

        period = financial_year_for()

        # 2. Get or create obligation & lock
        obligation = await self.get_or_create_group_obligation(group_id, period)
        locked = await self.obligations.get_by_id_for_update(obligation.id)
        if locked is None:
            raise NotFoundException("GroupPaymentObligation", str(obligation.id))

        # 3. Verify fee is not already PAID
        if locked.status == GroupObligationStatus.PAID.value or locked.pending_amount <= 0:
            raise BadRequestException("Fee is already PAID for this group and period")

        if locked.status == GroupObligationStatus.NOT_APPLICABLE.value:
            raise BadRequestException("Group has 0 eligible members; no fee to pay")

        # 4. Re-calculate total amount server-side
        counts_map = await self.groups.get_eligible_member_counts([group_id])
        member_count = counts_map.get(group_id, 0)
        rate = Decimal(str(settings.group_member_rate or 100.00))
        total_amount = Decimal(member_count) * rate
        amount_to_pay = min(total_amount, Decimal(str(locked.pending_amount)))

        if amount_to_pay <= 0:
            raise BadRequestException("No outstanding amount to pay")

        # 5. Convert to paise
        amount_in_paise = int(amount_to_pay * 100)

        # 6. Create Razorpay order
        receipt = f"fee_{group_id}_{period}"
        notes = {
            "group_id": str(group_id),
            "obligation_id": str(locked.id),
            "workflow": PaymentWorkflow.GROUP_ADMIN_PAYMENT_LINK.value,
        }
        if fee_id:
            notes["fee_id"] = str(fee_id)

        razorpay_order = create_razorpay_order(
            amount=amount_to_pay,
            currency="INR",
            receipt=receipt,
            notes=notes,
        )
        razorpay_order_id = razorpay_order["id"]

        # 7. Create payment record
        payment = await self.payments.create(
            group_id=group_id,
            obligation_id=locked.id,
            fee_id=fee_id,
            order_id=razorpay_order_id,
            amount=amount_to_pay,
            currency="INR",
            status=PaymentStatus.PENDING.value,
            provider="razorpay",
            workflow=PaymentWorkflow.GROUP_ADMIN_PAYMENT_LINK.value,
            provider_metadata=json.dumps(razorpay_order),
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
            created_by=user.id,
        )

        await self.transactions.create_for_payment(
            payment,
            transaction_type="ORDER_CREATED",
            status=PaymentStatus.PENDING.value,
            group_id=group_id,
            obligation_id=locked.id,
            razorpay_order_id=razorpay_order_id,
            amount=amount_to_pay,
            payment_method="checkout",
        )

        await self.audit.log(
            AuditAction.PAYMENT_CREATE,
            entity_type="payment",
            entity_id=payment.id,
            details={
                "order_id": razorpay_order_id,
                "group_id": str(group_id),
                "obligation_id": str(locked.id),
                "amount": str(amount_to_pay),
                "workflow": "GROUP_ADMIN_FLUTTER_CHECKOUT",
            },
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await self.session.flush()

        response = GroupFeeOrderResponse(
            payment_id=payment.id,
            razorpay_order_id=razorpay_order_id,
            amount=amount_in_paise,
            currency="INR",
            razorpay_key_id=settings.razorpay_key_id,
            group_id=group_id,
            group_name=locked.group_name,
        )
        return response.model_dump(mode="json")

    async def verify_group_fee_payment(
        self,
        *,
        razorpay_order_id: str,
        razorpay_payment_id: str,
        razorpay_signature: str,
        payment_id: uuid.UUID | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        user_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Verify Razorpay payment signature for group fee payment (Flutter app flow).

        Security: Verifies HMAC-SHA256 signature using the server-side key secret.
        On success, updates payment + obligation ledger + fee record.
        """
        from app.schemas.group_fee import GroupFeeVerifyResponse

        # 1. Verify cryptographic signature
        is_valid = verify_razorpay_payment_signature(
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_signature=razorpay_signature,
        )
        if not is_valid:
            logger.warning(
                "Invalid payment signature for order=%s payment=%s",
                razorpay_order_id,
                razorpay_payment_id,
            )
            raise BadRequestException("Invalid payment signature")

        # 2. Find payment by order_id (or payment_id)
        payment = await self.payments.get_by_order_id(razorpay_order_id)
        if payment is None and payment_id:
            payment = await self.payments.get_by_id(payment_id)
        if payment is None:
            raise NotFoundException("Payment", razorpay_order_id)

        # 3. Idempotency: if already verified, return success
        if payment.status == PaymentStatus.SUCCESS.value:
            existing_receipt = await self.receipt_service.get_by_payment_id(payment.id)
            response = GroupFeeVerifyResponse(
                status="SUCCESS",
                message="Payment already verified",
                transaction_id=payment.provider_reference or razorpay_payment_id,
                paid_at=payment.paid_at,
                receipt_url=existing_receipt.download_url if existing_receipt else None,
            )
            return response.model_dump(mode="json")

        if payment.status != PaymentStatus.PENDING.value:
            raise BadRequestException(f"Cannot verify a {payment.status} payment")

        # 4. Server-side verification with Razorpay API
        rz_payment = fetch_razorpay_payment(razorpay_payment_id)
        if rz_payment.get("status") != "captured":
            raise BadRequestException(
                f"Payment {razorpay_payment_id} is not captured on gateway "
                f"(status: {rz_payment.get('status')})"
            )

        captured_amount = Decimal(str(rz_payment.get("amount", 0))) / Decimal(100)
        payment_method = rz_payment.get("method", "checkout")
        paid_at = datetime.now(UTC)

        # 5. Update payment record
        payment.status = PaymentStatus.SUCCESS.value
        payment.provider_reference = razorpay_payment_id
        payment.paid_at = paid_at
        payment.provider_metadata = json.dumps(rz_payment)

        # 6. Record transaction
        await self.transactions.create_for_payment(
            payment,
            transaction_type="PAYMENT_CAPTURED",
            status=PaymentStatus.SUCCESS.value,
            group_id=payment.group_id,
            obligation_id=payment.obligation_id,
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            provider_transaction_id=razorpay_payment_id,
            payment_method=payment_method,
            amount=captured_amount,
            paid_at=paid_at,
            gateway_response=json.dumps(rz_payment),
        )

        # 7. Update obligation ledger
        if payment.obligation_id:
            obligation = await self.obligations.get_by_id_for_update(payment.obligation_id)
            if obligation:
                await self._recalculate_obligation_ledger(obligation)

        # 8. Update fee record to PAID
        if payment.fee_id:
            fee_result = await self.session.execute(
                select(Fee).where(Fee.id == payment.fee_id)
            )
            fee = fee_result.scalar_one_or_none()
            if fee:
                fee.status = FeeStatus.PAID.value

        await self.audit.log(
            AuditAction.PAYMENT_VERIFY,
            entity_type="payment",
            entity_id=payment.id,
            details={
                "order_id": razorpay_order_id,
                "razorpay_payment_id": razorpay_payment_id,
                "amount": str(captured_amount),
                "workflow": "GROUP_ADMIN_FLUTTER_CHECKOUT",
            },
            ip_address=ip_address,
            user_agent=user_agent,
        )

        try:
            from app.services.notification_service import create_payment_notification

            # Resolve group from member if payment.group_id was not set
            if not payment.group_id and payment.member_id:
                m_res = await self.session.execute(
                    select(Member)
                    .options(selectinload(Member.group))
                    .where(Member.id == payment.member_id)
                    .limit(1)
                )
                m = m_res.scalar_one_or_none()
                if m and m.group_id:
                    payment.group_id = m.group_id

            group_name = None
            if payment.group_id:
                grp = await self.groups.get_by_id(payment.group_id)
                if grp:
                    group_name = grp.name

            receipt = None
            try:
                receipt = await self.receipt_service.get_or_create_receipt(payment)
            except Exception as exc:
                logger.warning("Failed to generate group fee receipt: %s", exc)

            receipt_no = receipt.receipt_number if receipt else razorpay_payment_id
            receipt_url = receipt.download_url if receipt else None

            payer_name = None
            if payment.member_id:
                m_res = await self.session.execute(
                    select(Member).where(Member.id == payment.member_id).limit(1)
                )
                m = m_res.scalar_one_or_none()
                if m:
                    parts = [m.first_name, getattr(m, "middle_name", None), m.last_name]
                    payer_name = " ".join(p.strip() for p in parts if p and p.strip())
            if not payer_name and user_id:
                u_res = await self.session.execute(
                    select(User).where(User.id == user_id).limit(1)
                )
                u = u_res.scalar_one_or_none()
                if u and u.full_name:
                    payer_name = u.full_name

            await create_payment_notification(
                self.session,
                category="group_payment",
                amount=captured_amount,
                group_id=payment.group_id,
                donor_name=payer_name,
                group_name=group_name,
                receipt_no=receipt_no,
                transaction_id=razorpay_payment_id,
                order_id=razorpay_order_id,
                recipient_id=user_id,
                payment_id=payment.id,
                sent_at=paid_at,
                link="/admin/payments",
            )
        except Exception as exc:
            logger.warning("Failed to create group fee notification: %s", exc)

        await self.session.flush()

        response = GroupFeeVerifyResponse(
            status="SUCCESS",
            message="Payment verified successfully",
            transaction_id=razorpay_payment_id,
            paid_at=paid_at,
            receipt_url=receipt_url,
        )
        return response.model_dump(mode="json")

    @staticmethod
    def _build_annual_fee_search_condition(search: str):
        """Build multi-token AND search across all annual fee payment history fields."""
        from app.repositories.search_utils import (
            combine_token_search,
            contains_variants,
            ilike_contains,
            like_patterns,
        )
        from app.utils.search_normalize import tokenize_search_query

        tokens = tokenize_search_query(search)
        if not tokens:
            return None

        def _term_cond(term: str):
            _, _, contains, _ = like_patterns(term)
            amount_str = cast(Payment.amount, String)
            amount_int_str = cast(cast(Payment.amount, Integer), String)
            paid_at_ist = func.timezone("Asia/Kolkata", Payment.paid_at)
            paid_at_utc = Payment.paid_at
            paid_year = func.extract("year", paid_at_ist).cast(Integer)
            paid_month = func.extract("month", paid_at_ist).cast(Integer)
            derived_fy = case(
                (
                    paid_month >= 4,
                    func.concat(cast(paid_year, String), "-", cast(paid_year + 1, String)),
                ),
                else_=func.concat(cast(paid_year - 1, String), "-", cast(paid_year, String)),
            )
            return or_(
                ilike_contains(Payment.order_id, contains),
                ilike_contains(Payment.provider_reference, contains),
                ilike_contains(amount_str, contains),
                ilike_contains(amount_int_str, contains),
                ilike_contains(func.to_char(paid_at_ist, "DD/MM/YYYY"), contains),
                ilike_contains(func.to_char(paid_at_ist, "YYYY-MM-DD"), contains),
                ilike_contains(func.to_char(paid_at_utc, "DD/MM/YYYY"), contains),
                ilike_contains(func.to_char(paid_at_utc, "YYYY-MM-DD"), contains),
                ilike_contains(derived_fy, contains),
                Payment.group_id.in_(
                    select(SocialGroup.id).where(
                        SocialGroup.is_deleted.is_(False),
                        or_(
                            contains_variants(SocialGroup.name, term),
                            contains_variants(SocialGroup.name_hi, term),
                            ilike_contains(SocialGroup.group_id, contains),
                        ),
                    )
                ),
                Payment.obligation_id.in_(
                    select(GroupPaymentObligation.id).where(
                        or_(
                            ilike_contains(GroupPaymentObligation.billing_period, contains),
                            contains_variants(GroupPaymentObligation.group_name, term),
                        )
                    )
                ),
                Payment.fee_id.in_(
                    select(Fee.id).where(ilike_contains(Fee.financial_year, contains))
                ),
                Payment.created_by.in_(
                    select(User.id).where(contains_variants(User.full_name, term))
                ),
                select(Receipt.id)
                .where(
                    Receipt.payment_id == Payment.id,
                    or_(
                        ilike_contains(Receipt.receipt_number, contains),
                        ilike_contains(Receipt.financial_year, contains),
                        contains_variants(Receipt.group_name, term),
                        contains_variants(Receipt.payer_name, term),
                    ),
                )
                .exists(),
                select(PaymentTransaction.id)
                .where(
                    PaymentTransaction.payment_id == Payment.id,
                    or_(
                        ilike_contains(PaymentTransaction.payment_method, contains),
                        ilike_contains(PaymentTransaction.provider_transaction_id, contains),
                        ilike_contains(PaymentTransaction.razorpay_payment_id, contains),
                    ),
                )
                .exists(),
            )

        clean_q = " ".join(tokens)
        return combine_token_search(_term_cond(clean_q), tokens, _term_cond)

    async def list_group_payment_history(
        self,
        group_id: uuid.UUID,
        *,
        search: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Return paginated past successful fee payments for a group with optional keyword search."""
        from app.schemas.group_fee import GroupPaymentHistoryItem

        stmt = select(Payment).where(
            Payment.group_id == group_id,
            Payment.status == PaymentStatus.SUCCESS.value,
            or_(
                Payment.obligation_id.isnot(None),
                Payment.workflow.in_(
                    [
                        PaymentWorkflow.SUPER_ADMIN_CHECKOUT.value,
                        PaymentWorkflow.GROUP_ADMIN_PAYMENT_LINK.value,
                    ]
                ),
            ),
        )
        if search and search.strip():
            cond = self._build_annual_fee_search_condition(search)
            if cond is not None:
                stmt = stmt.where(cond)

        total = (
            await self.session.execute(select(func.count()).select_from(stmt.subquery()))
        ).scalar_one()

        offset = (page - 1) * page_size
        result = await self.session.execute(
            stmt.options(
                selectinload(Payment.group),
                selectinload(Payment.obligation),
                selectinload(Payment.fee),
            )
            .order_by(Payment.paid_at.desc().nullslast(), Payment.created_at.desc(), Payment.id.asc())
            .limit(page_size)
            .offset(offset)
        )
        payments = list(result.scalars().all())

        payment_ids = [p.id for p in payments]
        receipt_map: dict[uuid.UUID, Receipt] = {}
        method_map: dict[uuid.UUID, str] = {}
        user_map: dict[uuid.UUID, str] = {}
        if payment_ids:
            rc_res = await self.session.execute(
                select(Receipt).where(Receipt.payment_id.in_(payment_ids))
            )
            for r in rc_res.scalars().all():
                receipt_map[r.payment_id] = r

            tx_res = await self.session.execute(
                select(PaymentTransaction.payment_id, PaymentTransaction.payment_method)
                .where(
                    PaymentTransaction.payment_id.in_(payment_ids),
                    PaymentTransaction.status == PaymentStatus.SUCCESS.value,
                )
                .order_by(PaymentTransaction.created_at.desc())
            )
            for pid, m in tx_res.all():
                if pid not in method_map and m:
                    method_map[pid] = m

            creator_ids = list({p.created_by for p in payments if p.created_by})
            if creator_ids:
                u_res = await self.session.execute(
                    select(User.id, User.full_name).where(User.id.in_(creator_ids))
                )
                for uid, uname in u_res.all():
                    if uname:
                        user_map[uid] = uname

        items: list[dict[str, Any]] = []
        for p in payments:
            receipt = receipt_map.get(p.id)
            fy = (
                (receipt.financial_year if receipt else None)
                or (p.obligation.billing_period if p.obligation else None)
                or (p.fee.financial_year if p.fee else None)
                or (financial_year_for(p.paid_at) if p.paid_at else financial_year_for())
            )
            group_name = (
                (p.group.name if p.group else None)
                or (p.obligation.group_name if p.obligation else None)
                or (receipt.group_name if receipt else None)
            )
            paid_by_name = (
                (user_map.get(p.created_by) if p.created_by else None)
                or (receipt.payer_name if receipt else None)
            )
            receipt_url = (
                receipt.download_url
                if receipt
                else f"{settings.public_base_url.rstrip('/')}/api/v1/payments/{p.id}/receipt/download"
            )
            item = GroupPaymentHistoryItem(
                payment_id=p.id,
                financial_year=fy,
                amount=float(p.amount),
                currency=p.currency,
                status=p.status,
                transaction_id=p.provider_reference,
                receipt_no=receipt.receipt_number if receipt else None,
                group_name=group_name,
                paid_by_name=paid_by_name,
                paid_at=p.paid_at,
                receipt_url=receipt_url,
                payment_method=method_map.get(p.id),
                created_at=p.created_at,
            )
            items.append(item.model_dump(mode="json"))

        total_pages = (int(total) + page_size - 1) // page_size if total > 0 else 0
        pagination = {
            "page": page,
            "page_size": page_size,
            "total": int(total),
            "total_pages": total_pages,
        }
        return items, pagination

    async def get_group_payment_history(
        self,
        group_id: uuid.UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Return list of past successful fee payments for a group."""
        page = (offset // max(limit, 1)) + 1
        items, _ = await self.list_group_payment_history(
            group_id=group_id, page=page, page_size=limit
        )
        return items

    async def verify(
        self,
        payment: Payment,
        *,
        provider_reference: str,
        status: PaymentStatus,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> Payment:
        if payment.status != PaymentStatus.PENDING.value:
            raise BadRequestException(f"Cannot verify a {payment.status} payment")

        final = status if status == PaymentStatus.SUCCESS else PaymentStatus.FAILED
        payment.status = final.value
        payment.provider_reference = provider_reference
        if final == PaymentStatus.SUCCESS:
            payment.paid_at = datetime.now(UTC)

        await self.transactions.create_for_payment(
            payment,
            transaction_type="PAYMENT_VERIFY",
            status=final.value,
            provider_transaction_id=provider_reference,
            amount=payment.amount,
        )
        await self.audit.log(
            AuditAction.PAYMENT_VERIFY,
            entity_type="payment",
            entity_id=payment.id,
            details={"order_id": payment.order_id, "status": final.value},
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await self.session.flush()
        await self.session.refresh(payment)
        return payment

    # ── Voluntary Contribution / Donation Flow ────────────────────────────

    async def _resolve_user_or_member_identity(
        self,
        *,
        user: Any | None = None,
        user_id: uuid.UUID | None = None,
        custom_name: str | None = None,
        custom_phone: str | None = None,
        member_id: uuid.UUID | None = None,
    ) -> tuple[str, str | None, Member | None]:
        """Authoritatively resolve donor/payer name, phone, and Member profile.

        Priority for Name:
        1. Explicit valid custom_name passed from the app (not placeholder/generic)
        2. Linked Member record: first_name [middle_name] last_name
        3. User profile: full_name (if not a generic placeholder like 'Group Admin User')
        4. Any non-empty member first_name or user full_name fallback
        5. "एक सदस्य" default fallback

        Priority for Phone:
        1. Explicit custom_phone
        2. Member.contact_phone
        3. User.phone_number

        Auto-links Member.user_id = user.id if matched via phone number.
        """
        GENERIC_NAMES = {
            "group admin user",
            "super admin user",
            "admin user",
            "admin",
            "user",
            "test user",
            "system admin",
            "null",
            "undefined",
            "none",
            "",
        }

        effective_user = user
        if effective_user is None and user_id is not None:
            u_res = await self.session.execute(select(User).where(User.id == user_id).limit(1))
            effective_user = u_res.scalar_one_or_none()

        eff_user_id = getattr(effective_user, "id", None) if effective_user else None
        member: Member | None = None

        # 1. Search member by user_id
        if eff_user_id is not None:
            m_res = await self.session.execute(
                select(Member)
                .options(selectinload(Member.group_memberships), selectinload(Member.group))
                .where(Member.user_id == eff_user_id, Member.is_deleted.is_(False))
                .limit(1)
            )
            member = m_res.scalar_one_or_none()

        # 2. Search member by member_id
        if member is None and member_id is not None:
            m_res = await self.session.execute(
                select(Member)
                .options(selectinload(Member.group_memberships), selectinload(Member.group))
                .where(Member.id == member_id, Member.is_deleted.is_(False))
                .limit(1)
            )
            member = m_res.scalar_one_or_none()

        # 3. Search member by phone number
        phone_to_match = (
            getattr(effective_user, "phone_number", None)
            or (custom_phone.strip() if custom_phone and custom_phone.strip() else None)
        )
        if member is None and phone_to_match:
            user_phone = str(phone_to_match).strip()
            digits = "".join(filter(str.isdigit, user_phone))
            phone_candidates = {user_phone, digits}
            if len(digits) >= 10:
                last10 = digits[-10:]
                phone_candidates.update({
                    last10,
                    f"+91{last10}",
                    f"+91 {last10}",
                    f"0{last10}",
                })
            phone_candidates.discard("")

            m_res = await self.session.execute(
                select(Member)
                .options(selectinload(Member.group_memberships), selectinload(Member.group))
                .where(Member.contact_phone.in_(phone_candidates), Member.is_deleted.is_(False))
                .limit(1)
            )
            member = m_res.scalar_one_or_none()
            if member and eff_user_id and not member.user_id:
                member.user_id = eff_user_id

        # Resolve authoritative name
        resolved_name: str | None = None

        # A) Explicit custom_name
        if custom_name and custom_name.strip():
            clean_custom = custom_name.strip()
            if clean_custom.lower() not in GENERIC_NAMES:
                resolved_name = clean_custom

        # B) Member profile name
        if not resolved_name and member:
            parts = [member.first_name, getattr(member, "middle_name", None), member.last_name]
            m_full = " ".join(p.strip() for p in parts if p and p.strip())
            if m_full and m_full.lower() not in GENERIC_NAMES:
                resolved_name = m_full

        # C) User full_name
        if not resolved_name and effective_user and getattr(effective_user, "full_name", None):
            u_full = str(effective_user.full_name).strip()
            if u_full and u_full.lower() not in GENERIC_NAMES:
                resolved_name = u_full

        # D) Fallback
        if not resolved_name:
            if member and member.first_name:
                resolved_name = member.first_name.strip()
            elif effective_user and getattr(effective_user, "full_name", None):
                resolved_name = str(effective_user.full_name).strip()
            else:
                resolved_name = "एक सदस्य"

        # Resolve phone
        resolved_phone: str | None = None
        if custom_phone and custom_phone.strip():
            resolved_phone = custom_phone.strip()
        elif member and getattr(member, "contact_phone", None):
            resolved_phone = member.contact_phone
        elif effective_user and getattr(effective_user, "phone_number", None):
            resolved_phone = effective_user.phone_number

        return resolved_name, resolved_phone, member

    async def create_contribution_order(
        self,
        *,
        amount: Decimal,
        user: Any,
        group_id: uuid.UUID | None = None,
        event_id: uuid.UUID | None = None,
        purpose: str | None = None,
        notes: str | None = None,
        donor_name: str | None = None,
        donor_phone: str | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        """Create a Razorpay order for voluntary contribution (no obligation lock).

        Anyone (MEMBER, GROUP_ADMIN, SUPER_ADMIN) can contribute any custom amount,
        multiple times, without being blocked by previous payments.
        """
        from app.schemas.payment import ContributionOrderResponse

        if not user:
            raise ForbiddenException("Authentication required")

        if amount <= Decimal("0"):
            raise BadRequestException("Contribution amount must be greater than 0")

        donor_full_name, donor_contact_phone, member = await self._resolve_user_or_member_identity(
            user=user,
            custom_name=donor_name,
            custom_phone=donor_phone,
        )

        member_id: uuid.UUID | None = member.id if member else None
        member_group_id: uuid.UUID | None = member.group_id if member else None
        if member and not member_group_id and member.group_memberships:
            sorted_memberships = sorted(member.group_memberships, key=lambda m: m.priority)
            member_group_id = sorted_memberships[0].group_id

        # Optional group check:
        # Priority: explicit group_id parameter > user.group_id > member.group_id
        effective_group_id = group_id or getattr(user, "group_id", None) or member_group_id
        if effective_group_id is not None:
            grp = await self.groups.get_by_id(effective_group_id)
            if grp is None:
                if group_id is not None:
                    raise NotFoundException("Group", str(group_id))
                effective_group_id = None

        receipt = f"cnt_{uuid.uuid4().hex[:14]}"
        amount_in_paise = int(amount * 100)

        order_notes = {
            "workflow": PaymentWorkflow.MEMBER_CONTRIBUTION.value,
            "user_id": str(user.id),
            "purpose": (purpose or "General Contribution")[:100],
            "donor_name": (donor_full_name or "")[:100],
            "donor_phone": (donor_contact_phone or "")[:30],
        }
        if effective_group_id:
            order_notes["group_id"] = str(effective_group_id)
        if event_id:
            order_notes["event_id"] = str(event_id)

        razorpay_order = create_razorpay_order(
            amount=amount,
            currency="INR",
            receipt=receipt,
            notes=order_notes,
        )
        razorpay_order_id = razorpay_order["id"]

        metadata = {
            "razorpay_order": razorpay_order,
            "purpose": purpose,
            "notes": notes,
            "event_id": str(event_id) if event_id else None,
            "donor_user_id": str(user.id),
            "donor_name": donor_full_name,
            "donor_phone": donor_contact_phone,
        }

        payment = await self.payments.create(
            member_id=member_id,
            group_id=effective_group_id,
            obligation_id=None,
            fee_id=None,
            order_id=razorpay_order_id,
            amount=amount,
            currency="INR",
            status=PaymentStatus.PENDING.value,
            provider="razorpay",
            workflow=PaymentWorkflow.MEMBER_CONTRIBUTION.value,
            provider_metadata=json.dumps(metadata),
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
            created_by=user.id,
        )

        await self.transactions.create_for_payment(
            payment,
            transaction_type="ORDER_CREATED",
            status=PaymentStatus.PENDING.value,
            group_id=effective_group_id,
            razorpay_order_id=razorpay_order_id,
            amount=amount,
            payment_method="checkout",
        )

        await self.audit.log(
            AuditAction.PAYMENT_CREATE,
            entity_type="payment",
            entity_id=payment.id,
            details={
                "order_id": razorpay_order_id,
                "amount": str(amount),
                "workflow": PaymentWorkflow.MEMBER_CONTRIBUTION.value,
                "purpose": purpose,
            },
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await self.session.flush()

        response = ContributionOrderResponse(
            payment_id=payment.id,
            order_id=payment.order_id,
            razorpay_order_id=razorpay_order_id,
            razorpay_key_id=settings.razorpay_key_id,
            amount=amount_in_paise,
            amount_in_rupees=amount,
            currency="INR",
            group_id=effective_group_id,
            purpose=purpose,
        )
        return response.model_dump(mode="json")

    async def verify_contribution_payment(
        self,
        *,
        razorpay_order_id: str,
        razorpay_payment_id: str,
        razorpay_signature: str,
        payment_id: uuid.UUID | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        user_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Verify Razorpay payment signature for voluntary contribution."""
        from app.schemas.payment import ContributionVerifyResponse

        # 1. Verify HMAC-SHA256 signature
        is_valid = verify_razorpay_payment_signature(
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_signature=razorpay_signature,
        )
        if not is_valid:
            logger.warning(
                "Invalid payment signature for contribution order=%s payment=%s",
                razorpay_order_id,
                razorpay_payment_id,
            )
            raise BadRequestException("Invalid payment signature")

        # 2. Find payment by order_id or payment_id
        payment = await self.payments.get_by_order_id(razorpay_order_id)
        if payment is None and payment_id:
            payment = await self.payments.get_by_id(payment_id)
        if payment is None:
            raise NotFoundException("Payment", razorpay_order_id)

        # Extract metadata
        purpose = None
        donor_name = None
        donor_phone = None
        meta = {}
        if payment.provider_metadata:
            try:
                meta = (
                    json.loads(payment.provider_metadata)
                    if isinstance(payment.provider_metadata, str)
                    else dict(payment.provider_metadata or {})
                )
                purpose = meta.get("purpose")
                donor_name = meta.get("donor_name")
                donor_phone = meta.get("donor_phone")
            except Exception:
                meta = {}

        donor_user_id = None
        if meta.get("donor_user_id"):
            try:
                donor_user_id = uuid.UUID(str(meta.get("donor_user_id")))
            except Exception:
                pass

        # Authoritatively resolve name and member profile
        resolved_name, resolved_phone, member = await self._resolve_user_or_member_identity(
            user_id=user_id or donor_user_id,
            custom_name=donor_name,
            custom_phone=donor_phone,
            member_id=payment.member_id,
        )
        donor_name = resolved_name
        donor_phone = resolved_phone or donor_phone

        if not payment.member_id and member:
            payment.member_id = member.id
        if not payment.group_id and member and member.group_id:
            payment.group_id = member.group_id

        # 3. Idempotency check: if already success, return immediately
        if payment.status == PaymentStatus.SUCCESS.value:
            existing_receipt = await self.receipt_service.get_by_payment_id(payment.id)
            if not existing_receipt:
                try:
                    existing_receipt = await self.receipt_service.get_or_create_receipt(
                        payment,
                        donor_name=donor_name,
                        donor_phone=donor_phone,
                        purpose=purpose,
                    )
                except Exception as exc:
                    logger.warning("Failed to create receipt in idempotency branch: %s", exc)

            response = ContributionVerifyResponse(
                status="SUCCESS",
                message="Contribution already verified",
                transaction_id=payment.provider_reference or razorpay_payment_id,
                amount=payment.amount,
                currency=payment.currency,
                paid_at=payment.paid_at,
                purpose=purpose,
                donor_name=donor_name,
                receipt_url=existing_receipt.download_url if existing_receipt else None,
            )
            return response.model_dump(mode="json")

        if payment.status != PaymentStatus.PENDING.value:
            raise BadRequestException(f"Cannot verify a {payment.status} payment")

        # 4. Gateway check
        rz_payment = fetch_razorpay_payment(razorpay_payment_id)
        if rz_payment.get("status") != "captured":
            raise BadRequestException(
                f"Payment {razorpay_payment_id} is not captured on gateway "
                f"(status: {rz_payment.get('status')})"
            )

        captured_amount = Decimal(str(rz_payment.get("amount", 0))) / Decimal(100)
        payment_method = rz_payment.get("method", "checkout")
        paid_at = datetime.now(UTC)

        # 5. Update payment record
        payment.status = PaymentStatus.SUCCESS.value
        payment.provider_reference = razorpay_payment_id
        payment.paid_at = paid_at

        meta["razorpay_payment"] = rz_payment
        meta["donor_name"] = donor_name
        if donor_phone:
            meta["donor_phone"] = donor_phone
        payment.provider_metadata = json.dumps(meta)

        # 6. Record transaction
        await self.transactions.create_for_payment(
            payment,
            transaction_type="PAYMENT_CAPTURED",
            status=PaymentStatus.SUCCESS.value,
            group_id=payment.group_id,
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            provider_transaction_id=razorpay_payment_id,
            payment_method=payment_method,
            amount=captured_amount,
            paid_at=paid_at,
            gateway_response=json.dumps(rz_payment),
        )

        await self.audit.log(
            AuditAction.PAYMENT_VERIFY,
            entity_type="payment",
            entity_id=payment.id,
            details={
                "order_id": razorpay_order_id,
                "razorpay_payment_id": razorpay_payment_id,
                "amount": str(captured_amount),
                "workflow": PaymentWorkflow.MEMBER_CONTRIBUTION.value,
            },
            ip_address=ip_address,
            user_agent=user_agent,
        )

        # 7. Receipt and Notification
        group_name = None
        if payment.group_id:
            grp = await self.groups.get_by_id(payment.group_id)
            if grp:
                group_name = grp.name

        receipt = None
        try:
            receipt = await self.receipt_service.get_or_create_receipt(
                payment,
                donor_name=donor_name,
                donor_phone=donor_phone,
                purpose=purpose,
            )
        except Exception as exc:
            logger.warning("Failed to generate contribution receipt: %s", exc)

        receipt_no = receipt.receipt_number if receipt else razorpay_payment_id
        receipt_url = receipt.download_url if receipt else None

        try:
            from app.services.notification_service import create_payment_notification

            member_user_id = user_id or donor_user_id or (member.user_id if member else None)

            await create_payment_notification(
                self.session,
                category="contribution",
                amount=captured_amount,
                group_id=payment.group_id,
                donor_name=donor_name,
                group_name=group_name,
                purpose=purpose or "Voluntary Contribution",
                receipt_no=receipt_no,
                transaction_id=razorpay_payment_id,
                order_id=razorpay_order_id,
                recipient_id=member_user_id,
                payment_id=payment.id,
                sent_at=paid_at,
                link="/admin/contributions",
            )
        except Exception as exc:
            logger.warning("Failed to create contribution notification: %s", exc)

        await self.session.flush()

        response = ContributionVerifyResponse(
            status="SUCCESS",
            message="Contribution payment verified successfully",
            transaction_id=razorpay_payment_id,
            amount=captured_amount,
            currency=payment.currency,
            paid_at=paid_at,
            purpose=purpose,
            donor_name=donor_name,
            receipt_url=receipt_url,
        )
        return response.model_dump(mode="json")

    async def _resolve_member_id_for_user(self, user: Any) -> uuid.UUID | None:
        """Look up the Member.id associated with a User (by user_id, then contact_phone)."""
        user_id = getattr(user, "id", None)
        member_id: uuid.UUID | None = None
        if user_id is not None:
            member_stmt = (
                select(Member.id)
                .where(Member.user_id == user_id, Member.is_deleted.is_(False))
                .limit(1)
            )
            member_id = (await self.session.execute(member_stmt)).scalar_one_or_none()

        if member_id is None and user and getattr(user, "phone_number", None):
            user_phone = str(user.phone_number).strip()
            digits = "".join(filter(str.isdigit, user_phone))
            phone_candidates = {user_phone, digits}
            if len(digits) >= 10:
                last10 = digits[-10:]
                phone_candidates.update({last10, f"+91{last10}", f"0{last10}"})
            phone_candidates.discard("")
            member_stmt = (
                select(Member.id)
                .where(Member.contact_phone.in_(phone_candidates), Member.is_deleted.is_(False))
                .limit(1)
            )
            member_id = (await self.session.execute(member_stmt)).scalar_one_or_none()
        return member_id

    async def list_contributions(
        self,
        *,
        user: Any,
        group_id: uuid.UUID | None = None,
        search: str | None = None,
        location: str | None = None,
        status: str | None = None,
        my_only: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """List past voluntary contributions (strictly MEMBER_CONTRIBUTION workflow).

        When ``my_only=True``, returns ONLY the authenticated user's own
        contributions (GPay/PhonePe style) regardless of role.
        """
        from app.core.constants import RoleName, resolve_role_name
        from app.models.group import SocialGroup
        from app.repositories.payment_repository import PaymentRepository
        from app.repositories.search_utils import ilike_contains, like_patterns
        from app.schemas.payment import ContributionHistoryItem

        role = resolve_role_name(user.role.name) if user and user.role else RoleName.MEMBER
        target_status = status or PaymentStatus.SUCCESS.value

        stmt = select(Payment).where(
            Payment.workflow == PaymentWorkflow.MEMBER_CONTRIBUTION.value,
            Payment.status == target_status,
        )

        if my_only:
            user_id = getattr(user, "id", None)
            member_id = await self._resolve_member_id_for_user(user)
            personal_conds = []
            if member_id is not None:
                personal_conds.append(Payment.member_id == member_id)
            if user_id is not None:
                personal_conds.append(
                    Payment.provider_metadata.contains(f'"donor_user_id": "{user_id}"')
                )
                personal_conds.append(
                    and_(
                        Payment.created_by == user_id,
                        or_(
                            Payment.provider_metadata.is_(None),
                            ~Payment.provider_metadata.contains('"is_manual": true'),
                        ),
                    )
                )
            if personal_conds:
                stmt = stmt.where(or_(*personal_conds))
            else:
                stmt = stmt.where(Payment.id.is_(None))
        elif role == RoleName.SUPER_ADMIN:
            if group_id:
                stmt = stmt.where(Payment.group_id == group_id)
        elif role == RoleName.GROUP_ADMIN:
            effective_group_id = group_id or getattr(user, "group_id", None)
            if effective_group_id is not None:
                stmt = stmt.where(Payment.group_id == effective_group_id)
            else:
                stmt = stmt.where(Payment.id.is_(None))
        elif role == RoleName.GUEST:
            stmt = stmt.where(Payment.id.is_(None))
        else:
            # MEMBER: filter to payments linked to their member id, user id, or group
            user_id = getattr(user, "id", None)
            member_id = await self._resolve_member_id_for_user(user)

            if member_id is not None and user_id is not None:
                stmt = stmt.where(
                    or_(
                        Payment.member_id == member_id,
                        Payment.provider_metadata.contains(f'"donor_user_id": "{user_id}"'),
                        Payment.created_by == user_id,
                    )
                )
            elif member_id is not None:
                stmt = stmt.where(Payment.member_id == member_id)
            elif user_id is not None:
                stmt = stmt.where(
                    or_(
                        Payment.provider_metadata.contains(f'"donor_user_id": "{user_id}"'),
                        Payment.created_by == user_id,
                    )
                )
            elif getattr(user, "group_id", None):
                stmt = stmt.where(Payment.group_id == user.group_id)
            else:
                stmt = stmt.where(Payment.id.is_(None))

        rank_expr = None
        if search and search.strip():
            where_cond, rank_expr = PaymentRepository.build_contribution_search_expressions(
                search.strip()
            )
            if where_cond is not None:
                stmt = stmt.where(where_cond)

        if location:
            _, _, loc_needle, _ = like_patterns(location)
            stmt = stmt.where(
                or_(
                    Payment.group_id.in_(
                        select(SocialGroup.id).where(
                            SocialGroup.is_deleted.is_(False),
                            or_(
                                ilike_contains(SocialGroup.city, loc_needle),
                                ilike_contains(SocialGroup.state, loc_needle),
                                ilike_contains(SocialGroup.name, loc_needle),
                            ),
                        )
                    ),
                    Payment.member_id.in_(
                        select(Member.id).where(
                            Member.is_deleted.is_(False),
                            or_(
                                ilike_contains(Member.profile_data["city"].astext, loc_needle),
                                ilike_contains(Member.profile_data["state"].astext, loc_needle),
                            ),
                        )
                    ),
                )
            )

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await self.session.execute(count_stmt)).scalar_one()

        offset = (page - 1) * page_size
        order_clauses = (
            [rank_expr.asc(), Payment.paid_at.desc().nullslast(), Payment.created_at.desc()]
            if rank_expr is not None
            else [Payment.paid_at.desc().nullslast(), Payment.created_at.desc()]
        )
        stmt = (
            stmt.options(
                selectinload(Payment.group),
                selectinload(Payment.member).selectinload(Member.group),
            )
            .order_by(*order_clauses)
            .limit(page_size)
            .offset(offset)
        )
        result = await self.session.execute(stmt)
        payments = list(result.scalars().all())

        payment_ids = [p.id for p in payments]
        receipt_map: dict[uuid.UUID, Receipt] = {}
        if payment_ids:
            rc_res = await self.session.execute(
                select(Receipt).where(Receipt.payment_id.in_(payment_ids))
            )
            for r in rc_res.scalars().all():
                receipt_map[r.payment_id] = r

        items: list[dict[str, Any]] = []
        for p in payments:
            purpose = None
            notes = None
            donor_name = None
            donor_phone = None
            payment_method = None
            receipt_no = p.order_id
            if p.provider_metadata:
                try:
                    meta = json.loads(p.provider_metadata) if isinstance(p.provider_metadata, str) else p.provider_metadata
                    purpose = meta.get("purpose")
                    raw_notes = meta.get("notes")
                    if isinstance(raw_notes, str):
                        notes = raw_notes
                    elif isinstance(raw_notes, dict):
                        n_val = raw_notes.get("notes") or raw_notes.get("purpose")
                        notes = str(n_val) if n_val and isinstance(n_val, (str, int, float)) else None
                    else:
                        notes = None
                    donor_name = meta.get("donor_name")
                    donor_phone = meta.get("donor_phone")
                    payment_method = meta.get("payment_method")
                    receipt_no = meta.get("receipt_no") or p.order_id
                except Exception:
                    pass

            receipt = receipt_map.get(p.id)
            if receipt:
                receipt_no = receipt.receipt_number
                receipt_url = receipt.download_url
            else:
                receipt_url = f"{settings.public_base_url.rstrip('/')}/api/v1/payments/{p.id}/receipt/download"

            group_name = p.group.name if p.group else None
            effective_group_id = p.group_id
            if not group_name and p.member and p.member.group:
                group_name = p.member.group.name
                if not effective_group_id:
                    effective_group_id = p.member.group_id

            member_name = None
            if p.member:
                member_name = f"{p.member.first_name} {p.member.last_name or ''}".strip()
                if not donor_phone and hasattr(p.member, "contact_phone"):
                    donor_phone = p.member.contact_phone
            elif donor_name:
                member_name = donor_name

            item = ContributionHistoryItem(
                id=p.id,
                order_id=p.order_id,
                transaction_id=p.provider_reference,
                receipt_no=receipt_no,
                receipt_url=receipt_url,
                amount=p.amount,
                currency=p.currency,
                status=p.status,
                group_id=effective_group_id,
                group_name=group_name,
                member_id=p.member_id,
                member_name=member_name,
                donor_name=donor_name or member_name,
                donor_phone=donor_phone,
                payment_method=payment_method or ("OFFLINE" if p.provider in ("OFFLINE", "BANK_DIRECT") else "ONLINE"),
                purpose=purpose,
                notes=notes,
                paid_at=p.paid_at,
                created_at=p.created_at,
            )
            items.append(item.model_dump(mode="json"))

        pagination = {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size if total > 0 else 0,
        }
        return items, pagination

    async def record_manual_contribution(
        self,
        *,
        amount: Decimal,
        donor_name: str,
        donor_phone: str | None = None,
        group_id: uuid.UUID | None = None,
        member_id: uuid.UUID | None = None,
        payment_method: str = "CASH",
        transaction_id: str | None = None,
        purpose: str | None = None,
        notes: str | None = None,
        paid_at: datetime | None = None,
        current_user: Any = None,
    ) -> dict[str, Any]:
        """Record an offline / direct voluntary contribution by Admin."""
        from app.core.constants import PaymentStatus, PaymentWorkflow
        from datetime import timezone

        if amount <= Decimal("0"):
            raise BadRequestException("Contribution amount must be greater than 0")

        group_name = None
        if group_id:
            grp = await self.groups.get_by_id(group_id)
            if grp:
                group_name = grp.name

        member_name = donor_name
        if member_id:
            m_res = await self.session.execute(
                select(Member)
                .options(selectinload(Member.group))
                .where(Member.id == member_id)
                .limit(1)
            )
            m = m_res.scalar_one_or_none()
            if m:
                member_name = f"{m.first_name} {m.last_name or ''}".strip()
                if not donor_phone and getattr(m, "contact_phone", None):
                    donor_phone = m.contact_phone
                if not group_id and m.group_id:
                    group_id = m.group_id
                    if not group_name and m.group:
                        group_name = m.group.name

        pay_time = paid_at or datetime.now(timezone.utc)
        receipt_code = f"REC-{uuid.uuid4().hex[:8].upper()}"
        order_code = f"cnt_man_{uuid.uuid4().hex[:10]}"
        txn_ref = transaction_id or f"TXN-{uuid.uuid4().hex[:10].upper()}"

        meta = {
            "purpose": purpose or "General Contribution",
            "notes": notes,
            "donor_name": donor_name,
            "donor_phone": donor_phone,
            "payment_method": payment_method.upper(),
            "receipt_no": receipt_code,
            "recorded_by": str(getattr(current_user, "id", "admin")),
            "is_manual": True,
        }

        payment = await self.payments.create(
            member_id=member_id,
            group_id=group_id,
            obligation_id=None,
            fee_id=None,
            order_id=order_code,
            amount=amount,
            currency="INR",
            status=PaymentStatus.SUCCESS.value,
            provider="OFFLINE" if payment_method.upper() in ("CASH", "CHEQUE") else "BANK_DIRECT",
            provider_reference=txn_ref,
            paid_at=pay_time,
            provider_metadata=json.dumps(meta),
            workflow=PaymentWorkflow.MEMBER_CONTRIBUTION.value,
            created_by=getattr(current_user, "id", None),
        )

        receipt = None
        try:
            receipt = await self.receipt_service.get_or_create_receipt(
                payment,
                donor_name=donor_name or member_name,
                donor_phone=donor_phone,
                purpose=purpose or "General Contribution",
                notes=notes,
            )
        except Exception as exc:
            logger.warning("Failed to generate manual contribution receipt: %s", exc)

        final_receipt_no = receipt.receipt_number if receipt else receipt_code
        final_receipt_url = receipt.download_url if receipt else None

        try:
            from app.services.notification_service import create_payment_notification

            member_user_id = None
            if member_id:
                m_res = await self.session.execute(select(Member).where(Member.id == member_id).limit(1))
                m = m_res.scalar_one_or_none()
                if m:
                    member_user_id = m.user_id

            await create_payment_notification(
                self.session,
                category="contribution",
                amount=amount,
                group_id=group_id,
                donor_name=donor_name or member_name,
                group_name=group_name,
                purpose=purpose or "General Contribution",
                receipt_no=final_receipt_no,
                transaction_id=txn_ref,
                order_id=order_code,
                recipient_id=member_user_id,
                payment_id=payment.id,
                sent_at=pay_time,
                link="/admin/contributions",
            )
        except Exception as exc:
            logger.warning("Failed to create manual contribution notification: %s", exc)

        return {
            "id": str(payment.id),
            "order_id": payment.order_id,
            "transaction_id": txn_ref,
            "receipt_no": final_receipt_no,
            "receipt_url": final_receipt_url,
            "amount": float(payment.amount),
            "currency": payment.currency,
            "status": payment.status,
            "group_id": str(group_id) if group_id else None,
            "group_name": group_name,
            "member_id": str(member_id) if member_id else None,
            "member_name": member_name,
            "donor_name": donor_name,
            "donor_phone": donor_phone,
            "payment_method": payment_method.upper(),
            "purpose": purpose or "General Contribution",
            "notes": notes,
            "paid_at": pay_time.isoformat(),
            "created_at": payment.created_at.isoformat() if hasattr(payment, "created_at") else pay_time.isoformat(),
        }

    @staticmethod
    def _annual_fee_condition():
        return or_(
            Payment.obligation_id.isnot(None),
            Payment.workflow.in_(
                [
                    PaymentWorkflow.SUPER_ADMIN_CHECKOUT.value,
                    PaymentWorkflow.GROUP_ADMIN_PAYMENT_LINK.value,
                ]
            ),
        )

    async def list_annual_fee_payments(
        self,
        *,
        user: Any,
        my_only: bool = False,
        group_id: uuid.UUID | None = None,
        billing_period: str | None = None,
        search: str | None = None,
        status: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """List Annual Group Fee payments (strictly isolated from contributions & ads).

        - ``my_only=True`` (Mobile App):
          GROUP_ADMIN sees only their group's annual fee payments; SUPER_ADMIN
          sees only payments they initiated or for their own assigned group.
        - ``my_only=False`` (Admin Panel):
          SUPER_ADMIN sees all groups' annual fee transactions.
        """
        from app.core.constants import RoleName, resolve_role_name
        from app.repositories.search_utils import ilike_contains, like_patterns
        from app.schemas.payment import AnnualFeeHistoryItem

        role = resolve_role_name(user.role.name) if user and user.role else RoleName.MEMBER
        target_status = status or PaymentStatus.SUCCESS.value

        stmt = select(Payment).where(
            self._annual_fee_condition(),
            Payment.status == target_status,
        )

        if my_only:
            if role not in (RoleName.SUPER_ADMIN, RoleName.GROUP_ADMIN):
                raise ForbiddenException("Only Group Admins or Super Admins can view annual fee receipts")

            user_id = getattr(user, "id", None)
            user_group_id = getattr(user, "group_id", None)
            if role == RoleName.SUPER_ADMIN:
                conds = []
                if user_id is not None:
                    conds.append(Payment.created_by == user_id)
                if user_group_id is not None:
                    conds.append(Payment.group_id == user_group_id)
                stmt = stmt.where(or_(*conds)) if conds else stmt.where(Payment.id.is_(None))
            else:
                if user_group_id is not None:
                    stmt = stmt.where(Payment.group_id == user_group_id)
                elif user_id is not None:
                    stmt = stmt.where(Payment.created_by == user_id)
                else:
                    stmt = stmt.where(Payment.id.is_(None))
        else:
            if role != RoleName.SUPER_ADMIN:
                raise ForbiddenException("Requires SUPER_ADMIN role")
            if group_id:
                stmt = stmt.where(Payment.group_id == group_id)

        if billing_period:
            stmt = stmt.where(
                Payment.obligation_id.in_(
                    select(GroupPaymentObligation.id).where(
                        GroupPaymentObligation.billing_period == billing_period
                    )
                )
            )

        if search and search.strip():
            cond = self._build_annual_fee_search_condition(search)
            if cond is not None:
                stmt = stmt.where(cond)

        total = (await self.session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
        offset = (page - 1) * page_size
        res = await self.session.execute(
            stmt.options(
                selectinload(Payment.group),
                selectinload(Payment.obligation),
                selectinload(Payment.fee),
            )
            .order_by(Payment.paid_at.desc().nullslast(), Payment.created_at.desc())
            .limit(page_size)
            .offset(offset)
        )
        payments = list(res.scalars().all())

        payment_ids = [p.id for p in payments]
        receipt_map: dict[uuid.UUID, Receipt] = {}
        method_map: dict[uuid.UUID, str] = {}
        user_map: dict[uuid.UUID, str] = {}

        if payment_ids:
            rc_res = await self.session.execute(
                select(Receipt).where(Receipt.payment_id.in_(payment_ids))
            )
            for r in rc_res.scalars().all():
                receipt_map[r.payment_id] = r

            tx_res = await self.session.execute(
                select(PaymentTransaction.payment_id, PaymentTransaction.payment_method)
                .where(
                    PaymentTransaction.payment_id.in_(payment_ids),
                    PaymentTransaction.status == PaymentStatus.SUCCESS.value,
                )
                .order_by(PaymentTransaction.created_at.desc())
            )
            for pid, m in tx_res.all():
                if pid not in method_map and m:
                    method_map[pid] = m

            creator_ids = list({p.created_by for p in payments if p.created_by})
            if creator_ids:
                u_res = await self.session.execute(
                    select(User.id, User.full_name).where(User.id.in_(creator_ids))
                )
                for uid, uname in u_res.all():
                    if uname:
                        user_map[uid] = uname

        items: list[dict[str, Any]] = []
        for p in payments:
            rc = receipt_map.get(p.id)
            fy = (
                (rc.financial_year if rc else None)
                or (p.obligation.billing_period if p.obligation else None)
                or (p.fee.financial_year if p.fee else None)
                or (financial_year_for(p.paid_at) if p.paid_at else financial_year_for())
            )
            group_name = (
                (p.group.name if p.group else None)
                or (p.obligation.group_name if p.obligation else None)
                or (rc.group_name if rc else None)
            )
            receipt_url = (
                rc.download_url
                if rc
                else f"{settings.public_base_url.rstrip('/')}/api/v1/payments/{p.id}/receipt/download"
            )
            item = AnnualFeeHistoryItem(
                id=p.id,
                order_id=p.order_id,
                transaction_id=p.provider_reference,
                receipt_no=rc.receipt_number if rc else None,
                receipt_url=receipt_url,
                group_id=p.group_id,
                group_name=group_name,
                financial_year=fy,
                member_count=p.obligation.member_count_snapshot if p.obligation else None,
                rate_per_member=float(p.obligation.rate_per_member) if p.obligation else None,
                amount=Decimal(str(p.amount)),
                currency=p.currency,
                status=p.status,
                paid_by_user_id=p.created_by,
                paid_by_name=(user_map.get(p.created_by) if p.created_by else None) or (rc.payer_name if rc else None),
                payment_method=method_map.get(p.id) or (rc.payment_method if rc else None) or "ONLINE",
                paid_at=p.paid_at,
                created_at=p.created_at,
            )
            items.append(item.model_dump(mode="json"))

        pagination = {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size if total > 0 else 0,
        }
        return items, pagination

    async def list_advertisement_payments(
        self,
        *,
        user: Any,
        my_only: bool = False,
        group_id: uuid.UUID | None = None,
        search: str | None = None,
        status: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """List Advertisement payments (strictly isolated from fees & contributions)."""
        from app.core.constants import RoleName, resolve_role_name
        from app.models.advertisement import Advertisement
        from app.repositories.search_utils import ilike_contains, like_patterns
        from app.schemas.payment import AdvertisementHistoryItem

        role = resolve_role_name(user.role.name) if user and user.role else RoleName.MEMBER
        target_status = status or PaymentStatus.SUCCESS.value

        stmt = select(Payment).where(
            Payment.workflow.in_(
                [
                    PaymentWorkflow.ADVERTISEMENT_SUBSCRIPTION.value,
                    PaymentWorkflow.GUEST_ADVERTISEMENT.value,
                ]
            ),
            Payment.status == target_status,
        )

        if my_only:
            user_id = getattr(user, "id", None)
            if user_id is None:
                stmt = stmt.where(Payment.id.is_(None))
            else:
                stmt = stmt.where(
                    or_(
                        Payment.created_by == user_id,
                        Payment.id.in_(
                            select(Advertisement.payment_id).where(
                                Advertisement.advertiser_id == user_id,
                                Advertisement.payment_id.isnot(None),
                            )
                        ),
                        Payment.provider_metadata.contains(f'"user_id": "{user_id}"'),
                    )
                )
        else:
            if role != RoleName.SUPER_ADMIN:
                raise ForbiddenException("Requires SUPER_ADMIN role")
            if group_id:
                stmt = stmt.where(Payment.group_id == group_id)

        if search and search.strip():
            _, _, contains, _ = like_patterns(search.strip())
            stmt = stmt.where(
                or_(
                    ilike_contains(Payment.order_id, contains),
                    ilike_contains(Payment.provider_reference, contains),
                    ilike_contains(Payment.provider_metadata, contains),
                    Payment.id.in_(
                        select(Advertisement.payment_id).where(
                            Advertisement.payment_id.isnot(None),
                            or_(
                                ilike_contains(Advertisement.title, contains),
                                ilike_contains(Advertisement.person_name, contains),
                                ilike_contains(Advertisement.mobile_number, contains),
                            ),
                        )
                    ),
                    select(Receipt.id)
                    .where(
                        Receipt.payment_id == Payment.id,
                        ilike_contains(Receipt.receipt_number, contains),
                    )
                    .exists(),
                )
            )

        total = (await self.session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
        offset = (page - 1) * page_size
        res = await self.session.execute(
            stmt.options(selectinload(Payment.group))
            .order_by(Payment.paid_at.desc().nullslast(), Payment.created_at.desc())
            .limit(page_size)
            .offset(offset)
        )
        payments = list(res.scalars().all())

        payment_ids = [p.id for p in payments]
        receipt_map: dict[uuid.UUID, Receipt] = {}
        ad_map: dict[uuid.UUID, Advertisement] = {}
        method_map: dict[uuid.UUID, str] = {}

        if payment_ids:
            rc_res = await self.session.execute(
                select(Receipt).where(Receipt.payment_id.in_(payment_ids))
            )
            for r in rc_res.scalars().all():
                receipt_map[r.payment_id] = r

            ad_res = await self.session.execute(
                select(Advertisement).where(Advertisement.payment_id.in_(payment_ids))
            )
            for a in ad_res.scalars().all():
                if a.payment_id:
                    ad_map[a.payment_id] = a

            tx_res = await self.session.execute(
                select(PaymentTransaction.payment_id, PaymentTransaction.payment_method)
                .where(
                    PaymentTransaction.payment_id.in_(payment_ids),
                    PaymentTransaction.status == PaymentStatus.SUCCESS.value,
                )
                .order_by(PaymentTransaction.created_at.desc())
            )
            for pid, m in tx_res.all():
                if pid not in method_map and m:
                    method_map[pid] = m

        items: list[dict[str, Any]] = []
        for p in payments:
            rc = receipt_map.get(p.id)
            ad = ad_map.get(p.id)
            meta: dict[str, Any] = {}
            if p.provider_metadata:
                try:
                    meta = (
                        json.loads(p.provider_metadata)
                        if isinstance(p.provider_metadata, str)
                        else dict(p.provider_metadata or {})
                    )
                except Exception:
                    meta = {}

            receipt_url = (
                rc.download_url
                if rc
                else f"{settings.public_base_url.rstrip('/')}/api/v1/payments/{p.id}/receipt/download"
            )
            item = AdvertisementHistoryItem(
                id=p.id,
                advertisement_id=ad.id if ad else None,
                title=(ad.title if ad else None) or meta.get("title"),
                advertiser_type=(ad.advertiser_type if ad else None) or meta.get("advertiser_type"),
                advertiser_name=(ad.person_name if ad else None) or meta.get("person_name") or (rc.payer_name if rc else None),
                advertiser_phone=(ad.mobile_number if ad else None) or meta.get("mobile_number") or (rc.payer_phone if rc else None),
                group_id=p.group_id,
                group_name=(p.group.name if p.group else None) or (rc.group_name if rc else None),
                order_id=p.order_id,
                transaction_id=p.provider_reference,
                receipt_no=rc.receipt_number if rc else None,
                receipt_url=receipt_url,
                amount=Decimal(str(p.amount)),
                currency=p.currency,
                status=p.status,
                payment_method=method_map.get(p.id) or meta.get("payment_method") or (rc.payment_method if rc else None) or "ONLINE",
                paid_at=p.paid_at,
                created_at=p.created_at,
            )
            items.append(item.model_dump(mode="json"))

        pagination = {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size if total > 0 else 0,
        }
        return items, pagination

