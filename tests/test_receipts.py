"""Unit tests for the Receipt Generation System."""

from __future__ import annotations

import io
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.constants import PaymentStatus, PaymentWorkflow, RoleName
from app.models.payment import Payment
from app.models.receipt import Receipt, ReceiptCounter
from app.models.user import Role, User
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
        receipt_number="JSSG_annual_10122026_0001",
        financial_year="2026-2027",
        amount=5000.0,
        currency="INR",
        payer_name="Rahul Jain",
        payer_phone="9876543210",
        group_name="JSSG Indore Main & Youth",
        purpose="Annual Central Federation Affiliation Fee",
        payment_method="ONLINE (Razorpay)",
        order_id="order_fee_12345",
        transaction_id="pay_fee_67890",
        member_count=50,
        rate_per_member=100.0,
    )
    assert isinstance(pdf_bytes, bytes)
    assert len(pdf_bytes) > 2000
    assert pdf_bytes.startswith(b"%PDF-")


def test_generate_donation_receipt_pdf():
    pdf_bytes = PDFReceiptGenerator.generate_receipt_pdf(
        receipt_type="DONATION",
        receipt_number="JSSG_don_10122026_0001",
        financial_year="2026-2027",
        amount=2100.0,
        currency="INR",
        payer_name="Amit Shah",
        payer_phone="9123456780",
        purpose="Shiksha & Seva Sahayog Fund",
        payment_method="UPI",
        order_id="order_don_12345",
        transaction_id="pay_don_67890",
    )
    assert isinstance(pdf_bytes, bytes)
    assert len(pdf_bytes) > 2000
    assert pdf_bytes.startswith(b"%PDF-")


def test_generate_advertisement_receipt_pdf():
    pdf_bytes = PDFReceiptGenerator.generate_receipt_pdf(
        receipt_type="ADVERTISEMENT",
        receipt_number="JSSG_adv_10122026_0001",
        financial_year="2026-2027",
        amount=3500.0,
        currency="INR",
        payer_name="Mahaveer Jewellers & Sons",
        payer_phone="9876501234",
        purpose="Advertisement: Festive Gold Offer",
        payment_method="ONLINE (Razorpay)",
        order_id="order_adv_12345",
        transaction_id="pay_adv_67890",
    )
    assert isinstance(pdf_bytes, bytes)
    assert len(pdf_bytes) > 2000
    assert pdf_bytes.startswith(b"%PDF-")


@pytest.mark.asyncio
async def test_receipt_service_workflow_distinction():
    """Verify DONATION, FEE (annual), and ADVERTISEMENT number formats and series."""
    mock_session = AsyncMock()
    mock_res = MagicMock()
    mock_res.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_res
    service = ReceiptService(mock_session)

    # Mock receipt repo
    service.receipts.get_by_payment_id = AsyncMock(return_value=None)
    service.receipts.allocate_next_number = AsyncMock(side_effect=[1, 2, 3])
    service.receipts.create = AsyncMock(side_effect=lambda **kwargs: Receipt(**kwargs))

    paid_dt = datetime(2026, 12, 10, 6, 30, tzinfo=timezone.utc)  # 10-12-2026 IST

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
            paid_at=paid_dt,
            workflow=PaymentWorkflow.MEMBER_CONTRIBUTION.value,
            provider_metadata='{"donor_name": "Suresh Jain", "purpose": "General Contribution"}',
        )

        don_receipt = await service.get_or_create_receipt(don_payment)
        assert don_receipt.receipt_type == "DONATION"
        assert don_receipt.receipt_number == "JSSG_don_10122026_0001"
        assert don_receipt.amount == Decimal("1100.00")

        # 2. Test Annual Group Fee Payment
        fee_payment = Payment(
            id=uuid.uuid4(),
            order_id="order_fee_001",
            amount=Decimal("5000.00"),
            currency="INR",
            status=PaymentStatus.SUCCESS.value,
            provider="razorpay",
            provider_reference="pay_fee_001",
            paid_at=paid_dt,
            workflow=PaymentWorkflow.SUPER_ADMIN_CHECKOUT.value,
            provider_metadata='{"group_name": "Jaipur Chapter"}',
        )

        fee_receipt = await service.get_or_create_receipt(fee_payment)
        assert fee_receipt.receipt_type == "FEE"
        assert fee_receipt.receipt_number == "JSSG_annual_10122026_0002"
        assert fee_receipt.amount == Decimal("5000.00")

        # 3. Test Advertisement Payment
        ad_payment = Payment(
            id=uuid.uuid4(),
            order_id="order_adv_001",
            amount=Decimal("2500.00"),
            currency="INR",
            status=PaymentStatus.SUCCESS.value,
            provider="razorpay",
            provider_reference="pay_adv_001",
            paid_at=paid_dt,
            workflow=PaymentWorkflow.GUEST_ADVERTISEMENT.value,
            provider_metadata='{"person_name": "Kiran Mehta", "title": "Diwali Ad"}',
        )

        ad_receipt = await service.get_or_create_receipt(ad_payment)
        assert ad_receipt.receipt_type == "ADVERTISEMENT"
        assert ad_receipt.receipt_number == "JSSG_adv_10122026_0003"
        assert ad_receipt.amount == Decimal("2500.00")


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


def test_download_by_new_receipt_number_sets_default_filename():
    """Downloading by JSSG_don_ddmmyyyy_seq sets exact filename in Content-Disposition."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.database import get_db

    fake_receipt = Receipt(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        receipt_number="JSSG_don_10122026_0001",
        receipt_type="DONATION",
        financial_year="2026-2027",
        amount=Decimal("1100.00"),
        currency="INR",
    )

    mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db

    try:
        with patch("app.main.bootstrap_app", new_callable=AsyncMock), \
             patch("app.main.redis_client.init", new_callable=AsyncMock), \
             patch("app.main.redis_client.close", new_callable=AsyncMock), \
             patch("app.services.receipt_service.ReceiptService.get_by_receipt_number", new_callable=AsyncMock) as mock_get_rc, \
             patch("app.services.receipt_service.ReceiptService.get_receipt_pdf_bytes", new_callable=AsyncMock) as mock_pdf:

            mock_get_rc.return_value = fake_receipt
            mock_pdf.return_value = (b"%PDF-1.4 Fake", "JSSG_don_10122026_0001.pdf")

            with TestClient(app) as client:
                res = client.get("/api/v1/payments/receipts/JSSG_don_10122026_0001/download")
                assert res.status_code == 200
                assert res.headers["content-type"] == "application/pdf"
                assert res.headers["content-disposition"] == 'attachment; filename="JSSG_don_10122026_0001.pdf"'
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_separated_mobile_my_and_admin_all_endpoints():
    """Verify Mobile App (/my) and Admin Panel (/admin/*) receipt endpoints & role scoping."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.database import get_db
    from app.dependencies import get_current_user

    def _make_user(role_name: RoleName, group_id: uuid.UUID | None = None) -> User:
        role = Role(id=uuid.uuid4(), name=role_name.value)
        u = User(
            id=uuid.uuid4(),
            full_name=f"{role_name.value} User",
            phone_number="+919999999999",
            password_hash="h",
            role_id=role.id,
            group_id=group_id,
        )
        u.role = role
        return u

    member_user = _make_user(RoleName.MEMBER)
    group_admin_user = _make_user(RoleName.GROUP_ADMIN, group_id=uuid.uuid4())
    super_admin_user = _make_user(RoleName.SUPER_ADMIN, group_id=uuid.uuid4())

    current = {"user": member_user}
    mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_current_user] = lambda: current["user"]

    pagination_stub = {"page": 1, "page_size": 20, "total": 0, "total_pages": 0}

    try:
        with patch("app.main.bootstrap_app", new_callable=AsyncMock), \
             patch("app.main.redis_client.init", new_callable=AsyncMock), \
             patch("app.main.redis_client.close", new_callable=AsyncMock), \
             patch("app.services.payment_service.PaymentService.list_contributions", new_callable=AsyncMock) as mock_contrib, \
             patch("app.services.payment_service.PaymentService.list_annual_fee_payments", new_callable=AsyncMock) as mock_annual, \
             patch("app.services.payment_service.PaymentService.list_advertisement_payments", new_callable=AsyncMock) as mock_ads:

            mock_contrib.return_value = ([], pagination_stub)
            mock_annual.return_value = ([], pagination_stub)
            mock_ads.return_value = ([], pagination_stub)

            with TestClient(app) as client:
                # 1. MEMBER: can access /contributions/my and /advertisements/my, blocked from /annual/my and /admin/*
                current["user"] = member_user
                assert client.get("/api/v1/payments/contributions/my").status_code == 200
                assert mock_contrib.call_args.kwargs["my_only"] is True
                assert client.get("/api/v1/payments/advertisements/my").status_code == 200
                assert mock_ads.call_args.kwargs["my_only"] is True
                assert client.get("/api/v1/payments/annual/my").status_code == 403
                assert client.get("/api/v1/payments/admin/annual").status_code == 403
                assert client.get("/api/v1/payments/admin/contributions").status_code == 403
                assert client.get("/api/v1/payments/admin/advertisements").status_code == 403

                # 2. GROUP_ADMIN: can access /annual/my, /contributions/my, /advertisements/my; blocked from /admin/*
                current["user"] = group_admin_user
                assert client.get("/api/v1/payments/annual/my").status_code == 200
                assert mock_annual.call_args.kwargs["my_only"] is True
                assert client.get("/api/v1/payments/contributions/my").status_code == 200
                assert mock_contrib.call_args.kwargs["my_only"] is True
                assert client.get("/api/v1/payments/admin/annual").status_code == 403
                assert client.get("/api/v1/payments/admin/contributions").status_code == 403
                assert client.get("/api/v1/payments/admin/advertisements").status_code == 403

                # 3. SUPER_ADMIN:
                #    - Mobile app (/my) passes my_only=True (GPay style personal/own-group view)
                #    - Admin panel (/admin/*) passes my_only=False (all groups view)
                current["user"] = super_admin_user
                assert client.get("/api/v1/payments/annual/my").status_code == 200
                assert mock_annual.call_args.kwargs["my_only"] is True

                assert client.get("/api/v1/payments/contributions/my").status_code == 200
                assert mock_contrib.call_args.kwargs["my_only"] is True

                assert client.get("/api/v1/payments/admin/annual").status_code == 200
                assert mock_annual.call_args.kwargs["my_only"] is False

                assert client.get("/api/v1/payments/admin/contributions").status_code == 200
                assert mock_contrib.call_args.kwargs["my_only"] is False

                assert client.get("/api/v1/payments/admin/advertisements").status_code == 200
                assert mock_ads.call_args.kwargs["my_only"] is False
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
