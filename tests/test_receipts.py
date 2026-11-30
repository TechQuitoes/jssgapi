"""Unit tests for the Receipt Generation System."""

from __future__ import annotations

import io
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.constants import PaymentStatus, PaymentWorkflow
from app.models.payment import Payment
from app.models.receipt import Receipt, ReceiptCounter
from app.services.pdf_receipt_generator import PDFReceiptGenerator, format_amount_in_words
from app.services.receipt_service import ReceiptService, _format_short_fy


def test_format_short_fy():
    assert _format_short_fy("2026-2027") == "26-27"
    assert _format_short_fy("2025-2026") == "25-26"
    assert _format_short_fy("invalid") == "invalid"


def test_amount_to_words():
    assert format_amount_in_words(100) == "One Hundred Rupees Only"
    assert format_amount_in_words(500) == "Five Hundred Rupees Only"
    assert format_amount_in_words(1000) == "One Thousand Rupees Only"
    assert format_amount_in_words(5000) == "Five Thousand Rupees Only"
    assert format_amount_in_words(15250) == "Fifteen Thousand Two Hundred and Fifty Rupees Only"
    assert format_amount_in_words(Decimal("2500.50")) == "Two Thousand Five Hundred Rupees and Fifty Paise Only"
    assert format_amount_in_words(100000) == "One Lakh Rupees Only"


def test_generate_fee_receipt_pdf():
    pdf_bytes = PDFReceiptGenerator.generate_receipt_pdf(
        receipt_type="FEE",
        receipt_number="JSSG/FEE/26-27/0001",
        financial_year="2026-2027",
        amount=5000.0,
        currency="INR",
        payer_name="Rahul Jain",
        payer_phone="9876543210",
        group_name="JSSG Indore Main",
        purpose="Annual Central Federation Affiliation Fee",
        payment_method="ONLINE (Razorpay)",
        order_id="order_fee_12345",
        transaction_id="pay_fee_67890",
        member_count=50,
        rate_per_member=100.0,
    )
    assert isinstance(pdf_bytes, bytes)
    assert len(pdf_bytes) > 2000
    # PDF magic number %PDF-
    assert pdf_bytes.startswith(b"%PDF-")


def test_generate_donation_receipt_pdf():
    pdf_bytes = PDFReceiptGenerator.generate_receipt_pdf(
        receipt_type="DONATION",
        receipt_number="JSSG/DON/26-27/0001",
        financial_year="2026-2027",
        amount=2100.0,
        currency="INR",
        payer_name="Amit Shah",
        payer_phone="9123456780",
        purpose="Shiksha Sahayog Fund",
        payment_method="UPI",
        order_id="order_don_12345",
        transaction_id="pay_don_67890",
    )
    assert isinstance(pdf_bytes, bytes)
    assert len(pdf_bytes) > 2000
    assert pdf_bytes.startswith(b"%PDF-")


@pytest.mark.asyncio
async def test_receipt_service_workflow_distinction():
    """Verify that FEE vs DONATION series are assigned correctly based on payment workflow."""
    mock_session = AsyncMock()
    mock_res = MagicMock()
    mock_res.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_res
    service = ReceiptService(mock_session)

    # Mock receipt repo
    service.receipts.get_by_payment_id = AsyncMock(return_value=None)
    service.receipts.allocate_next_number = AsyncMock(return_value=1)
    service.receipts.create = AsyncMock(side_effect=lambda **kwargs: Receipt(**kwargs))

    # Mock storage
    with patch("app.services.receipt_service.get_storage") as mock_storage_factory:
        mock_storage = MagicMock()
        mock_storage.upload_bytes.return_value = "https://cdn.jssg.org/receipts/test.pdf"
        mock_storage.serves_public_urls = True
        mock_storage_factory.return_value = mock_storage

        # 1. Test Donation Payment
        don_payment = Payment(
            id=uuid.uuid4(),
            order_id="order_don_001",
            amount=Decimal("1100.00"),
            currency="INR",
            status=PaymentStatus.SUCCESS.value,
            provider="razorpay",
            provider_reference="pay_don_001",
            workflow=PaymentWorkflow.MEMBER_CONTRIBUTION.value,
            provider_metadata='{"donor_name": "Suresh Jain", "purpose": "General Contribution"}',
        )

        don_receipt = await service.get_or_create_receipt(don_payment)
        assert don_receipt.receipt_type == "DONATION"
        assert "DON" in don_receipt.receipt_number
        assert don_receipt.amount == Decimal("1100.00")

        # 2. Test Group Fee Payment
        fee_payment = Payment(
            id=uuid.uuid4(),
            order_id="order_fee_001",
            amount=Decimal("5000.00"),
            currency="INR",
            status=PaymentStatus.SUCCESS.value,
            provider="razorpay",
            provider_reference="pay_fee_001",
            workflow=PaymentWorkflow.SUPER_ADMIN_CHECKOUT.value,
            provider_metadata='{"group_name": "Jaipur Chapter"}',
        )

        fee_receipt = await service.get_or_create_receipt(fee_payment)
        assert fee_receipt.receipt_type == "FEE"
        assert "FEE" in fee_receipt.receipt_number
        assert fee_receipt.amount == Decimal("5000.00")


@pytest.mark.asyncio
async def test_receipt_service_idempotency():
    """If receipt already exists, it must return the existing row without reallocating number."""
    mock_session = AsyncMock()
    mock_res = MagicMock()
    mock_res.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_res
    service = ReceiptService(mock_session)

    existing_receipt = Receipt(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        receipt_number="JSSG/FEE/26-27/0042",
        receipt_type="FEE",
        financial_year="2026-2027",
        amount=Decimal("5000.00"),
        download_url="https://cdn.jssg.org/receipts/42.pdf",
    )
    service.receipts.get_by_payment_id = AsyncMock(return_value=existing_receipt)
    service.receipts.allocate_next_number = AsyncMock()

    payment = Payment(
        id=existing_receipt.payment_id,
        order_id="order_42",
        amount=Decimal("5000.00"),
        status=PaymentStatus.SUCCESS.value,
        workflow=PaymentWorkflow.GROUP_ADMIN_PAYMENT_LINK.value,
    )

    result = await service.get_or_create_receipt(payment)
    assert result == existing_receipt
    assert result.receipt_number == "JSSG/FEE/26-27/0042"
    service.receipts.allocate_next_number.assert_not_called()


def test_receipt_api_endpoints():
    """Test receipt API endpoints with TestClient."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.database import get_db

    fake_payment_id = uuid.uuid4()
    fake_payment = Payment(
        id=fake_payment_id,
        order_id="order_test_api",
        amount=Decimal("1500.00"),
        currency="INR",
        status=PaymentStatus.SUCCESS.value,
        workflow=PaymentWorkflow.MEMBER_CONTRIBUTION.value,
        provider="razorpay",
        provider_reference="pay_test_api",
    )
    fake_receipt = Receipt(
        id=uuid.uuid4(),
        payment_id=fake_payment_id,
        receipt_number="JSSG/DON/26-27/0007",
        receipt_type="DONATION",
        financial_year="2026-2027",
        amount=Decimal("1500.00"),
        currency="INR",
        payer_name="Test Donor",
        download_url=f"/api/v1/payments/{fake_payment_id}/receipt/download",
    )

    mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db

    try:
        with patch("app.main.bootstrap_app", new_callable=AsyncMock), \
             patch("app.main.redis_client.init", new_callable=AsyncMock), \
             patch("app.main.redis_client.close", new_callable=AsyncMock), \
             patch("app.services.payment_service.PaymentRepository.get_by_id", new_callable=AsyncMock) as mock_get_pay, \
             patch("app.services.receipt_service.ReceiptService.get_or_create_receipt", new_callable=AsyncMock) as mock_get_rc, \
             patch("app.services.receipt_service.ReceiptService.get_receipt_pdf_bytes", new_callable=AsyncMock) as mock_pdf:

            mock_get_pay.return_value = fake_payment
            mock_get_rc.return_value = fake_receipt
            mock_pdf.return_value = (b"%PDF-1.4 Fake PDF Content", "JSSG-DON-26-27-0007.pdf")

            with TestClient(app) as client:
                # 1. Test GET /payments/{id}/receipt
                res_meta = client.get(f"/api/v1/payments/{fake_payment_id}/receipt")
                assert res_meta.status_code == 200
                data = res_meta.json()
                assert data["success"] is True
                assert data["data"]["receipt_number"] == "JSSG/DON/26-27/0007"
                assert data["data"]["receipt_type"] == "DONATION"

                # 2. Test GET /payments/{id}/receipt/download
                res_pdf = client.get(f"/api/v1/payments/{fake_payment_id}/receipt/download")
                assert res_pdf.status_code == 200
                assert res_pdf.headers["content-type"] == "application/pdf"
                assert "JSSG-DON-26-27-0007.pdf" in res_pdf.headers.get("content-disposition", "")
                assert res_pdf.content.startswith(b"%PDF-")

                # 3. Test GET /payments/{id}/receipt/download?inline=true
                res_inline = client.get(f"/api/v1/payments/{fake_payment_id}/receipt/download?inline=true")
                assert res_inline.status_code == 200
                assert "inline" in res_inline.headers.get("content-disposition", "")
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_resolve_donor_identity_priority():
    """Verify that donor identity resolution correctly resolves Member, User, or custom names."""
    from app.services.payment_service import PaymentService
    from app.models.user import User
    from app.models.member import Member

    mock_session = AsyncMock()
    service = PaymentService(mock_session)

    # 1. Custom donor name overrides user/member name
    user = User(id=uuid.uuid4(), full_name="Rajesh Dhelawat", phone_number="+919829115396")
    name, phone, member = await service._resolve_user_or_member_identity(
        user=user,
        custom_name="Late Shri Rameshchand Jain",
        custom_phone="9988776655",
    )
    assert name == "Late Shri Rameshchand Jain"
    assert phone == "9988776655"

    # 2. Generic user name ('Group Admin User') falls back to Member profile
    admin_user = User(id=uuid.uuid4(), full_name="Group Admin User", phone_number="+919238332334")
    linked_member = Member(
        id=uuid.uuid4(),
        user_id=admin_user.id,
        first_name="Hariom",
        middle_name="K",
        last_name="ji",
        contact_phone="+919238332334",
    )
    mock_res = MagicMock()
    mock_res.scalar_one_or_none.return_value = linked_member
    mock_session.execute.return_value = mock_res

    name, phone, m = await service._resolve_user_or_member_identity(user=admin_user)
    assert name == "Hariom K ji"
    assert phone == "+919238332334"
    assert m == linked_member

    # 3. Regular user without member profile uses User full_name
    mock_res_none = MagicMock()
    mock_res_none.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_res_none

    regular_user = User(id=uuid.uuid4(), full_name="Pankaj Pichholiya", phone_number="+919425083557")
    name, phone, m = await service._resolve_user_or_member_identity(user=regular_user)
    assert name == "Pankaj Pichholiya"
    assert phone == "+919425083557"
    assert m is None


@pytest.mark.asyncio
async def test_notification_message_formatting():
    """Verify that payment notifications include the exact payer/donor name for both categories."""
    from app.services.notification_service import create_payment_notification

    mock_session = AsyncMock()
    mock_session.flush = AsyncMock()

    added_notifications = []
    mock_session.add = lambda obj: added_notifications.append(obj)

    with patch("app.services.notification_service.send_push_notification_to_user", new_callable=AsyncMock), \
         patch("app.services.notification_service.get_admin_user_ids", new_callable=AsyncMock) as mock_admin_ids, \
         patch("app.services.notification_service.send_push_notification_to_users", new_callable=AsyncMock):

        mock_admin_ids.return_value = [uuid.uuid4()]
        target_member_user_id = uuid.uuid4()

        # 1. Contribution Notification Test
        await create_payment_notification(
            mock_session,
            category="contribution",
            amount=Decimal("500.00"),
            group_id=uuid.uuid4(),
            donor_name="Rajesh Dhelawat",
            group_name="Indore Main Group",
            purpose="Mandir Nirman",
            receipt_no="JSSG/DON/26-27/0001",
            recipient_id=target_member_user_id,
        )

        assert len(added_notifications) >= 2
        member_notif = added_notifications[0]
        admin_notif = added_notifications[1]

        assert "Rajesh Dhelawat" in admin_notif.body
        assert "Indore Main Group" in admin_notif.body
        assert "500" in admin_notif.body
        assert "सहयोग" in admin_notif.title
        assert member_notif.recipient_id == target_member_user_id
        assert "500" in member_notif.body

        # 2. Annual Group Fee Notification Test
        added_notifications.clear()
        await create_payment_notification(
            mock_session,
            category="group_payment",
            amount=Decimal("100.00"),
            group_id=uuid.uuid4(),
            donor_name="Hariom ji",
            group_name="Bhopal Chapter",
            receipt_no="JSSG/FEE/26-27/0001",
            recipient_id=target_member_user_id,
        )

        assert len(added_notifications) >= 2
        admin_fee_notif = added_notifications[1]
        assert "Hariom ji" in admin_fee_notif.body
        assert "Bhopal Chapter" in admin_fee_notif.body
        assert "100" in admin_fee_notif.body
