"""Self-contained unit tests for unpaid draft deletion and user-facing renewal."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.constants import AdvertisementStatus, PaymentStatus, RoleName
from app.dependencies import get_current_user, get_db
from app.main import app
from app.models.advertisement import Advertisement
from app.models.advertisement_subscription_plan import AdvertisementSubscriptionPlan
from app.models.payment import Payment
from app.schemas.advertisement import AdvertisementConfigOut


def _make_user(role_name: str, *, user_id: uuid.UUID | None = None, group_id: uuid.UUID | None = None):
    return SimpleNamespace(
        id=user_id or uuid.uuid4(),
        full_name=f"Test {role_name}",
        phone_number="+919876543210",
        is_active=True,
        group_id=group_id,
        role=SimpleNamespace(name=role_name),
    )


def _make_ad(
    *,
    owner_id: uuid.UUID,
    status: str = AdvertisementStatus.DRAFT.value,
    payment_status: str = PaymentStatus.PENDING.value,
    is_active: bool = False,
    end_date: datetime | None = None,
    group_id: uuid.UUID | None = None,
    payment: Payment | None = None,
    advertiser_type: str = "MEMBER",
) -> Advertisement:
    now = datetime.now(UTC)
    ad = Advertisement(
        id=uuid.uuid4(),
        title="Sample Ad",
        person_name="Owner Name",
        mobile_number="9876543210",
        media_type="IMAGE",
        placement="HOME_BANNER",
        status=status,
        is_active=is_active,
        payment_status=payment_status,
        payment_id=payment.id if payment else None,
        group_id=group_id,
        advertiser_id=owner_id,
        advertiser_type=advertiser_type,
        amount=Decimal("500.00"),
        subscription_months=1,
        currency="INR",
        start_date=now - timedelta(days=30),
        end_date=end_date,
        subscription_start_date=now - timedelta(days=30),
        subscription_expiry_date=end_date,
        is_deleted=False,
        created_at=now,
        updated_at=now,
    )
    ad.payment = payment
    ad.group = None
    ad.subscription_plan = None
    ad.guest_plan = None
    return ad


def _make_plan(*, target_role: str = "MEMBER", duration_type: str = "DAYS", duration_value: int = 10, price: str = "650.00"):
    return AdvertisementSubscriptionPlan(
        id=uuid.uuid4(),
        target_role=target_role,
        label=f"{duration_value} {duration_type}",
        duration_type=duration_type,
        duration_value=duration_value,
        months=1 if duration_type == "MONTHS" else 0,
        price=Decimal(price),
        currency="INR",
        sort_order=1,
        is_active=True,
        is_default=True,
    )


def _fake_db_session():
    session = MagicMock()
    session.flush = AsyncMock()
    session.refresh = AsyncMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.delete = AsyncMock()
    session.add = MagicMock()
    empty_res = MagicMock()
    empty_res.scalars.return_value.all.return_value = []
    empty_res.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=empty_res)
    return session


@pytest.fixture
def api_client():
    fake_db = _fake_db_session()
    state = {"user": _make_user(RoleName.MEMBER.value)}

    async def _override_db():
        yield fake_db

    async def _override_user():
        return state["user"]

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, fake_db, state
    finally:
        app.dependency_overrides.clear()


def test_owner_can_delete_unpaid_draft_and_cancel_pending_payment(api_client):
    client, _db, state = api_client
    owner = _make_user(RoleName.MEMBER.value)
    state["user"] = owner

    pending_payment = Payment(
        id=uuid.uuid4(),
        order_id="order_draft_123",
        amount=Decimal("500.00"),
        currency="INR",
        status=PaymentStatus.PENDING.value,
        provider="RAZORPAY",
        workflow="ADVERTISEMENT_SUBSCRIPTION",
    )
    ad = _make_ad(owner_id=owner.id, payment=pending_payment)

    with (
        patch("app.services.advertisement_service.AdvertisementRepository.get_by_id", new=AsyncMock(return_value=ad)),
        patch("app.services.advertisement_service.PaymentRepository.get_by_id", new=AsyncMock(return_value=pending_payment)),
        patch("app.services.advertisement_service.AdvertisementService.delete_all_for_ad", new=AsyncMock()),
        patch("app.services.advertisement_service.AdvertisementRepository.delete", new=AsyncMock()) as mock_del,
        patch("app.services.advertisement_service.AuditService.log", new=AsyncMock()),
    ):
        res = client.delete(f"/api/v1/advertisements/{ad.id}")

    assert res.status_code == 200, res.text
    assert res.json()["success"] is True
    assert pending_payment.status == PaymentStatus.CANCELLED.value
    mock_del.assert_awaited_once_with(ad)


def test_guest_and_member_cannot_delete_other_or_non_draft_ads(api_client):
    client, _db, state = api_client
    owner = _make_user(RoleName.GUEST.value)
    other = _make_user(RoleName.MEMBER.value)

    # 1. Non-owner gets 403
    ad_draft = _make_ad(owner_id=owner.id, advertiser_type="GUEST")
    state["user"] = other
    with patch("app.services.advertisement_service.AdvertisementRepository.get_by_id", new=AsyncMock(return_value=ad_draft)):
        res_forbidden = client.delete(f"/api/v1/advertisements/{ad_draft.id}")
    assert res_forbidden.status_code == 403

    # 2. Owner can delete via /my/{id} and /cancel
    state["user"] = owner
    with (
        patch("app.services.advertisement_service.AdvertisementRepository.get_by_id", new=AsyncMock(return_value=ad_draft)),
        patch("app.services.advertisement_service.AdvertisementService.delete_all_for_ad", new=AsyncMock()),
        patch("app.services.advertisement_service.AdvertisementRepository.delete", new=AsyncMock()),
        patch("app.services.advertisement_service.AuditService.log", new=AsyncMock()),
    ):
        assert client.delete(f"/api/v1/advertisements/my/{ad_draft.id}").status_code == 200
        assert client.post(f"/api/v1/advertisements/{ad_draft.id}/cancel").status_code == 200

    # 3. Non-draft / paid / approved / pending ads are blocked with 400
    for status_val, pay_val, active_val in [
        (AdvertisementStatus.PENDING_APPROVAL.value, "TEST_BYPASS", False),
        (AdvertisementStatus.APPROVED.value, "PAID", True),
        (AdvertisementStatus.DRAFT.value, "PAID", False),
        (AdvertisementStatus.REJECTED.value, "PAID", False),
    ]:
        blocked_ad = _make_ad(
            owner_id=owner.id,
            status=status_val,
            payment_status=pay_val,
            is_active=active_val,
            advertiser_type="GUEST",
        )
        with patch("app.services.advertisement_service.AdvertisementRepository.get_by_id", new=AsyncMock(return_value=blocked_ad)):
            r1 = client.delete(f"/api/v1/advertisements/{blocked_ad.id}")
            r2 = client.delete(f"/api/v1/advertisements/my/{blocked_ad.id}")
        assert r1.status_code == 400
        assert r1.json()["error_code"] == "ONLY_UNPAID_DRAFT_DELETABLE"
        assert r2.status_code == 400


def test_user_renew_only_allows_expired_ads(api_client):
    client, _db, state = api_client
    owner = _make_user(RoleName.MEMBER.value)
    state["user"] = owner
    now = datetime.now(UTC)

    for status_val, end_dt in [
        (AdvertisementStatus.REJECTED.value, now - timedelta(days=1)),
        (AdvertisementStatus.DRAFT.value, now - timedelta(days=1)),
        (AdvertisementStatus.PENDING_APPROVAL.value, now + timedelta(days=10)),
        (AdvertisementStatus.APPROVED.value, now + timedelta(days=5)),
    ]:
        ad = _make_ad(owner_id=owner.id, status=status_val, payment_status="PAID", end_date=end_dt)
        with patch("app.services.advertisement_service.AdvertisementRepository.get_by_id", new=AsyncMock(return_value=ad)):
            res = client.post(f"/api/v1/advertisements/{ad.id}/renew", json={"subscription_months": 1})
        assert res.status_code == 400
        assert res.json()["error_code"] == "AD_NOT_EXPIRED"


def test_user_renew_test_bypass_with_days_plan_goes_to_pending_approval(api_client):
    client, _db, state = api_client
    owner = _make_user(RoleName.MEMBER.value)
    state["user"] = owner
    past = datetime.now(UTC) - timedelta(days=3)
    ad = _make_ad(
        owner_id=owner.id,
        status=AdvertisementStatus.APPROVED.value,
        payment_status="PAID",
        is_active=True,
        end_date=past,
    )
    plan = _make_plan(target_role="MEMBER", duration_type="DAYS", duration_value=10, price="650.00")

    with (
        patch("app.services.advertisement_service.AdvertisementRepository.get_by_id", new=AsyncMock(return_value=ad)),
        patch(
            "app.services.advertisement_service.AdvertisementService.resolve_plan_for_booking",
            new=AsyncMock(return_value=(plan, False)),
        ),
        patch(
            "app.services.advertisement_service.AdvertisementService.get_config",
            new=AsyncMock(return_value=AdvertisementConfigOut(payment_mode="TEST_BYPASS", require_approval=True)),
        ),
        patch("app.services.advertisement_service.AuditService.log", new=AsyncMock()),
    ):
        res = client.post(
            f"/api/v1/advertisements/{ad.id}/renew",
            json={"plan_id": str(plan.id)},
        )

    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["payment_mode"] == "TEST_BYPASS"
    assert data["payment_required"] is False
    assert data["payment_status"] == "TEST_BYPASS"
    assert data["show_approval_popup"] is True
    assert ad.status == AdvertisementStatus.PENDING_APPROVAL.value
    assert ad.is_active is False
    assert ad.amount == Decimal("650.00")
    assert (ad.end_date - ad.start_date).days == 10


def test_user_renew_razorpay_mode_initiates_order_and_verifies_payment(api_client):
    client, _db, state = api_client
    owner = _make_user(RoleName.MEMBER.value)
    state["user"] = owner
    past = datetime.now(UTC) - timedelta(days=5)
    ad = _make_ad(
        owner_id=owner.id,
        status=AdvertisementStatus.EXPIRED.value,
        payment_status="PAID",
        is_active=False,
        end_date=past,
    )
    plan = _make_plan(target_role="MEMBER", duration_type="MONTHS", duration_value=2, price="1500.00")

    def _assign_payment_id(obj):
        if isinstance(obj, Payment) and obj.id is None:
            obj.id = uuid.uuid4()

    _db.add.side_effect = _assign_payment_id

    with (
        patch("app.services.advertisement_service.AdvertisementRepository.get_by_id", new=AsyncMock(return_value=ad)),
        patch(
            "app.services.advertisement_service.AdvertisementService.resolve_plan_for_booking",
            new=AsyncMock(return_value=(plan, False)),
        ),
        patch(
            "app.services.advertisement_service.AdvertisementService.get_config",
            new=AsyncMock(return_value=AdvertisementConfigOut(payment_mode="RAZORPAY", razorpay_enabled=True, require_approval=True)),
        ),
        patch(
            "app.services.advertisement_service.create_razorpay_order",
            return_value={"id": "order_renew_999", "amount": 150000, "currency": "INR", "status": "created"},
        ),
        patch("app.services.advertisement_service.AuditService.log", new=AsyncMock()),
    ):
        renew_res = client.post(
            f"/api/v1/advertisements/{ad.id}/renew",
            json={"plan_id": str(plan.id), "payment_status": "PAID"},
        )

    assert renew_res.status_code == 200, renew_res.text
    r_data = renew_res.json()["data"]
    assert r_data["payment_mode"] == "RAZORPAY"
    assert r_data["payment_required"] is True
    assert r_data["payment_status"] == "PENDING"
    assert r_data["payment"]["razorpay_order_id"] == "order_renew_999"
    assert r_data["payment"]["amount_in_paise"] == 150000
    # Ad stays EXPIRED until payment is actually verified
    assert ad.status == AdvertisementStatus.EXPIRED.value
    assert ad.end_date == past

    created_payment = _db.add.call_args[0][0]
    assert isinstance(created_payment, Payment)
    assert json.loads(created_payment.provider_metadata)["action"] == "renew"

    with (
        patch("app.services.advertisement_service.AdvertisementRepository.get_by_id", new=AsyncMock(return_value=ad)),
        patch("app.services.advertisement_service.PaymentRepository.get_by_order_id", new=AsyncMock(return_value=created_payment)),
        patch("app.services.advertisement_service.verify_razorpay_payment_signature", return_value=True),
        patch(
            "app.services.advertisement_service.fetch_razorpay_payment",
            return_value={"id": "pay_renew_999", "order_id": "order_renew_999", "status": "captured", "method": "upi"},
        ),
        patch("app.services.advertisement_service.PaymentTransactionRepository.get_by_razorpay_payment_id", new=AsyncMock(return_value=None)),
        patch("app.services.advertisement_service.PaymentTransactionRepository.create_for_payment", new=AsyncMock()),
        patch("app.services.advertisement_service.AuditService.log", new=AsyncMock()),
        patch("app.services.advertisement_service.ReceiptService.get_or_create_receipt", new=AsyncMock(return_value=SimpleNamespace(download_url="https://example.com/r.pdf", receipt_number="REC-1"))),
    ):
        verify_res = client.post(
            f"/api/v1/advertisements/{ad.id}/payment/verify",
            json={
                "razorpay_order_id": "order_renew_999",
                "razorpay_payment_id": "pay_renew_999",
                "razorpay_signature": "sig_ok",
            },
        )

    assert verify_res.status_code == 200, verify_res.text
    v_data = verify_res.json()["data"]
    assert v_data["payment_status"] == "PAID"
    assert v_data["show_approval_popup"] is True
    assert ad.status == AdvertisementStatus.PENDING_APPROVAL.value
    assert ad.is_active is False
    assert ad.amount == Decimal("1500.00")
    assert ad.subscription_plan_id == plan.id
    assert ad.end_date > past


def test_admin_razorpay_and_manual_renew_and_member_cannot_spoof_manual(api_client):
    client, _db, state = api_client
    now = datetime.now(UTC)
    past = now - timedelta(days=4)
    member = _make_user(RoleName.MEMBER.value)
    admin = _make_user(RoleName.SUPER_ADMIN.value)
    plan = _make_plan(target_role="ALL", duration_type="MONTHS", duration_value=3, price="9000.00")

    def _assign_payment_id(obj):
        if isinstance(obj, Payment) and obj.id is None:
            obj.id = uuid.uuid4()

    _db.add.side_effect = _assign_payment_id

    # 1. Member trying to spoof payment_method="WAIVED" still goes through TEST_BYPASS -> PENDING_APPROVAL
    state["user"] = member
    ad_mem = _make_ad(
        owner_id=member.id,
        status=AdvertisementStatus.EXPIRED.value,
        payment_status="PAID",
        is_active=False,
        end_date=past,
    )
    with (
        patch("app.services.advertisement_service.AdvertisementRepository.get_by_id", new=AsyncMock(return_value=ad_mem)),
        patch(
            "app.services.advertisement_service.AdvertisementService.resolve_plan_for_booking",
            new=AsyncMock(return_value=(plan, False)),
        ),
        patch(
            "app.services.advertisement_service.AdvertisementService.get_config",
            new=AsyncMock(return_value=AdvertisementConfigOut(payment_mode="TEST_BYPASS", require_approval=True)),
        ),
        patch("app.services.advertisement_service.AuditService.log", new=AsyncMock()),
    ):
        spoof_res = client.post(
            f"/api/v1/advertisements/{ad_mem.id}/renew",
            json={"subscription_months": 3, "payment_method": "WAIVED", "payment_status": "WAIVED"},
        )
    assert spoof_res.status_code == 200, spoof_res.text
    assert ad_mem.status == AdvertisementStatus.PENDING_APPROVAL.value
    assert ad_mem.payment_status == "TEST_BYPASS"
    assert ad_mem.is_active is False

    # 2. Super Admin "Pay Now" (payment_method="RAZORPAY") creates order & keeps ad EXPIRED until verified
    state["user"] = admin
    ad_adm = _make_ad(
        owner_id=member.id,
        status=AdvertisementStatus.APPROVED.value,
        payment_status="PAID",
        is_active=True,
        end_date=past,
    )
    with (
        patch("app.services.advertisement_service.AdvertisementRepository.get_by_id", new=AsyncMock(return_value=ad_adm)),
        patch("app.services.advertisement_service.AdvertisementSubscriptionPlanRepository.get_by_id", new=AsyncMock(return_value=plan)),
        patch(
            "app.services.advertisement_service.AdvertisementService.get_config",
            new=AsyncMock(return_value=AdvertisementConfigOut(payment_mode="TEST_BYPASS", require_approval=True)),
        ),
        patch(
            "app.services.advertisement_service.create_razorpay_order",
            return_value={"id": "order_admin_1", "amount": 900000, "currency": "INR", "status": "created"},
        ),
        patch("app.services.advertisement_service.AuditService.log", new=AsyncMock()),
    ):
        adm_rz = client.post(
            f"/api/v1/advertisements/{ad_adm.id}/renew",
            json={"plan_id": str(plan.id), "subscription_months": 3, "payment_method": "RAZORPAY"},
        )
    assert adm_rz.status_code == 200, adm_rz.text
    assert adm_rz.json()["data"]["payment_required"] is True
    assert adm_rz.json()["data"]["payment"]["razorpay_order_id"] == "order_admin_1"
    # Cancelled / not paid yet -> ad stays at old expired end_date!
    assert ad_adm.end_date == past

    # 3. Payment Link endpoint accepts renewal amount override without mutating ad
    with (
        patch("app.services.advertisement_service.AdvertisementRepository.get_by_id", new=AsyncMock(return_value=ad_adm)),
        patch(
            "app.integrations.razorpay.create_razorpay_payment_link",
            return_value={"id": "plink_123", "short_url": "https://rzp.io/i/plink_123"},
        ) as mock_link,
    ):
        link_res = client.post(
            f"/api/v1/advertisements/{ad_adm.id}/payment/link",
            json={"amount": 9000, "subscription_months": 3},
        )
    assert link_res.status_code == 200, link_res.text
    assert link_res.json()["data"]["short_url"] == "https://rzp.io/i/plink_123"
    assert float(link_res.json()["data"]["amount"]) == 9000.0
    assert mock_link.call_args.kwargs["amount"] == Decimal("9000.00")
    assert ad_adm.end_date == past


def test_renew_applies_even_if_order_paid_webhook_already_marked_payment_success(api_client):
    """If Razorpay order.paid webhook sets payment.status=SUCCESS before complete_ad_payment runs,
    renewal must STILL be applied (not skipped by ad.payment_status=='PAID' from previous cycle)."""
    client, _db, state = api_client
    owner = _make_user(RoleName.MEMBER.value)
    state["user"] = owner
    past = datetime.now(UTC) - timedelta(days=5)
    old_payment_id = uuid.uuid4()
    ad = _make_ad(
        owner_id=owner.id,
        status=AdvertisementStatus.APPROVED.value,
        payment_status="PAID",
        is_active=True,
        end_date=past,
    )
    ad.payment_id = old_payment_id

    plan_id = uuid.uuid4()
    new_end = datetime.now(UTC) + timedelta(days=30)
    renewal_payment = Payment(
        id=uuid.uuid4(),
        order_id="order_webhook_race_1",
        amount=Decimal("1.00"),
        currency="INR",
        status=PaymentStatus.SUCCESS.value,  # Simulate _handle_order_paid setting SUCCESS early
        provider="RAZORPAY",
        workflow="ADVERTISEMENT_SUBSCRIPTION",
        provider_metadata=json.dumps({
            "action": "renew",
            "advertisement_id": str(ad.id),
            "renewal": {
                "plan_id": str(plan_id),
                "is_guest_plan": False,
                "plan_label": "1 Month",
                "months": 1,
                "amount": "1.00",
                "currency": "INR",
                "start_date": datetime.now(UTC).isoformat(),
                "end_date": new_end.isoformat(),
                "require_approval": True,
            },
        }),
    )

    with (
        patch("app.services.advertisement_service.AdvertisementRepository.get_by_id", new=AsyncMock(return_value=ad)),
        patch("app.services.advertisement_service.PaymentRepository.get_by_order_id", new=AsyncMock(return_value=renewal_payment)),
        patch("app.services.advertisement_service.verify_razorpay_payment_signature", return_value=True),
        patch("app.services.advertisement_service.PaymentTransactionRepository.get_by_razorpay_payment_id", new=AsyncMock(return_value=None)),
        patch("app.services.advertisement_service.PaymentTransactionRepository.create_for_payment", new=AsyncMock()),
        patch("app.services.advertisement_service.AuditService.log", new=AsyncMock()),
        patch("app.services.advertisement_service.ReceiptService.get_or_create_receipt", new=AsyncMock(return_value=SimpleNamespace(download_url="https://example.com/r.pdf", receipt_number="REC-2"))),
    ):
        res = client.post(
            f"/api/v1/advertisements/{ad.id}/payment/verify",
            json={
                "razorpay_order_id": "order_webhook_race_1",
                "razorpay_payment_id": "pay_webhook_race_1",
                "razorpay_signature": "sig_ok",
            },
        )

    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["show_approval_popup"] is True
    assert ad.status == AdvertisementStatus.PENDING_APPROVAL.value
    assert ad.is_active is False
    assert ad.payment_id == renewal_payment.id
    assert ad.end_date > past
    assert json.loads(renewal_payment.provider_metadata)["renewal_applied"] is True


