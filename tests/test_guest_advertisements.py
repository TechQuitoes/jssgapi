"""End-to-end tests for Guest Advertisement Plans, Submission, Razorpay Payment, and Approval."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.core.constants import (
    AdvertisementStatus,
    PaymentStatus,
    PaymentWorkflow,
    RoleName,
)
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models.notification import Notification
from app.models.user import Role, User

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n\x2d\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _psycopg_url() -> str:
    return get_settings().database_url.replace(
        "postgresql+asyncpg://", "postgresql+psycopg2://"
    )


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def db_sync_engine():
    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def seed_guest_users(db_sync_engine):
    with Session(db_sync_engine) as session:
        super_role = session.execute(
            select(Role).where(Role.name == RoleName.SUPER_ADMIN.value)
        ).scalar_one()
        guest_role = session.execute(
            select(Role).where(Role.name == RoleName.GUEST.value)
        ).scalar_one()

        root = User(
            phone_number=f"+919{uuid.uuid4().int % 1000000000:09d}",
            full_name="Super Admin Guest Test",
            password_hash=hash_password("TestPass123!"),
            is_active=True,
            is_phone_verified=True,
            role_id=super_role.id,
        )
        guest1 = User(
            phone_number=f"+918{uuid.uuid4().int % 1000000000:09d}",
            full_name="Ramesh Guest",
            password_hash=hash_password("TestPass123!"),
            is_active=True,
            is_phone_verified=True,
            role_id=guest_role.id,
        )
        guest2 = User(
            phone_number=f"+917{uuid.uuid4().int % 1000000000:09d}",
            full_name="Other Guest",
            password_hash=hash_password("TestPass123!"),
            is_active=True,
            is_phone_verified=True,
            role_id=guest_role.id,
        )
        session.add_all([root, guest1, guest2])
        session.commit()

        return {
            "root_id": root.id,
            "root_token": create_access_token(subject=str(root.id)),
            "guest1_id": guest1.id,
            "guest1_token": create_access_token(subject=str(guest1.id)),
            "guest2_id": guest2.id,
            "guest2_token": create_access_token(subject=str(guest2.id)),
        }


def test_guest_plan_crud_separate_from_group_plans(client, seed_guest_users):
    root_headers = _auth(seed_guest_users["root_token"])
    guest_headers = _auth(seed_guest_users["guest1_token"])

    # Guest can list plans, cannot create/modify plans
    list_res = client.get("/api/v1/advertisements/guest/plans", headers=guest_headers)
    assert list_res.status_code == 200, list_res.text
    assert len(list_res.json()["data"]) >= 3

    forbidden_create = client.post(
        "/api/v1/advertisements/guest/plans",
        headers=guest_headers,
        json={"label": "Hack Plan", "duration_type": "DAYS", "duration_value": 5, "price": 10},
    )
    assert forbidden_create.status_code == 403

    # Super Admin creates custom 15 Days Guest Plan
    created = client.post(
        "/api/v1/advertisements/guest/plans",
        headers=root_headers,
        json={
            "label": "15 Days Trial",
            "description": "Short 15 day guest promo",
            "duration_type": "DAYS",
            "duration_value": 15,
            "price": 750.0,
            "sort_order": 0,
            "is_active": True,
            "is_default": False,
        },
    )
    assert created.status_code == 201, created.text
    plan = created.json()["data"]
    assert plan["label"] == "15 Days Trial"
    assert plan["duration_type"] == "DAYS"
    assert plan["duration_value"] == 15
    assert float(plan["price"]) == 750.0

    # Super Admin adjusts price up/down manually
    updated = client.put(
        f"/api/v1/advertisements/guest/plans/{plan['id']}",
        headers=root_headers,
        json={"price": 650.0},
    )
    assert updated.status_code == 200, updated.text
    assert float(updated.json()["data"]["price"]) == 650.0

    # Group plans remain untouched
    group_plans = client.get("/api/v1/advertisements/subscription-durations")
    assert group_plans.status_code == 200
    assert [float(p["price"]) for p in group_plans.json()["data"]] == [2000.0, 4000.0, 6000.0]

    # Cleanup unused plan
    deleted = client.delete(
        f"/api/v1/advertisements/guest/plans/{plan['id']}",
        headers=root_headers,
    )
    assert deleted.status_code == 200
    assert deleted.json()["data"]["deleted"] is True


def test_guest_submit_pay_verify_and_super_admin_approve_flow(
    client, seed_guest_users, db_sync_engine
):
    root_headers = _auth(seed_guest_users["root_token"])
    guest1_headers = _auth(seed_guest_users["guest1_token"])
    guest2_headers = _auth(seed_guest_users["guest2_token"])

    # Enable live Razorpay mode for this payment verification flow test
    cfg_on = client.put(
        "/api/v1/advertisements/config",
        headers=root_headers,
        json={"payment_mode": "RAZORPAY"},
    )
    assert cfg_on.status_code == 200, cfg_on.text
    assert cfg_on.json()["data"]["payment_mode"] == "RAZORPAY"

    try:
        # Create a dedicated 10-day Guest Plan for exact end-date calculation test
        plan_res = client.post(
            "/api/v1/advertisements/guest/plans",
            headers=root_headers,
            json={
                "label": "10 Days Spotlight",
                "duration_type": "DAYS",
                "duration_value": 10,
                "price": 1200.0,
                "is_active": True,
            },
        )
        assert plan_res.status_code == 201, plan_res.text
        plan_id = plan_res.json()["data"]["id"]

        ist_tz = timezone(timedelta(hours=5, minutes=30))
        start_date_str = datetime.now(ist_tz).date().isoformat()

        # 1. Guest submits Ad form with Cover + Large image
        with patch("app.services.advertisement_service.create_razorpay_order") as mock_order:
            mock_order.return_value = {
                "id": f"order_guest_{uuid.uuid4().hex[:10]}",
                "amount": 120000,
                "currency": "INR",
                "status": "created",
            }
            submit_res = client.post(
                "/api/v1/advertisements/guest/submit",
                headers=guest1_headers,
                data={
                    "person_name": "Ramesh Jain",
                    "mobile_number": "9876543210",
                    "title": "Navkar Jewellers Festive Sale",
                    "start_date": start_date_str,
                    "guest_plan_id": plan_id,
                    "description": "Flat 20% off making charges",
                },
                files={
                    "cover_image": ("cover.png", PNG_BYTES, "image/png"),
                    "large_image": ("large.png", PNG_BYTES, "image/png"),
                },
            )

        assert submit_res.status_code == 201, submit_res.text
        payload = submit_res.json()["data"]
        ad = payload["advertisement"]
        pay_info = payload["payment"]
        ad_id = ad["id"]
        rzp_order_id = pay_info["razorpay_order_id"]

        assert ad["advertiser_type"] == "GUEST"
        assert ad["status"] == AdvertisementStatus.DRAFT.value
        assert ad["is_active"] is False
        assert ad["payment_status"] == PaymentStatus.PENDING.value
        assert ad["guest_plan_label"] == "10 Days Spotlight"
        assert float(ad["amount"]) == 1200.0
        assert ad["cover_image_url"] is not None
        assert ad["large_image_url"] is not None

        # End date must equal start_date + 10 days
        start_dt = datetime.fromisoformat(ad["start_date"].replace("Z", "+00:00"))
        end_dt = datetime.fromisoformat(ad["end_date"].replace("Z", "+00:00"))
        assert (end_dt - start_dt).days == 10
        assert pay_info["amount_in_paise"] == 120000

        # 2. Cannot approve before payment
        unpaid_approve = client.post(
            f"/api/v1/advertisements/{ad_id}/approve",
            headers=root_headers,
            json={"approve": True},
        )
        assert unpaid_approve.status_code == 400

        # 3. Another guest cannot verify or retry payment for this ad
        foreign_verify = client.post(
            f"/api/v1/advertisements/guest/{ad_id}/payment/verify",
            headers=guest2_headers,
            json={
                "razorpay_order_id": rzp_order_id,
                "razorpay_payment_id": "pay_hack",
                "razorpay_signature": "sig_hack",
            },
        )
        assert foreign_verify.status_code == 403

        # 4. Invalid Razorpay signature must be rejected
        with patch(
            "app.services.advertisement_service.verify_razorpay_payment_signature",
            return_value=False,
        ):
            bad_sig = client.post(
                f"/api/v1/advertisements/guest/{ad_id}/payment/verify",
                headers=guest1_headers,
                json={
                    "razorpay_order_id": rzp_order_id,
                    "razorpay_payment_id": "pay_bad",
                    "razorpay_signature": "bad_sig",
                },
            )
        assert bad_sig.status_code == 400

        # 5. Valid payment verification -> PENDING_APPROVAL (NOT active yet!)
        rzp_payment_id = f"pay_guest_{uuid.uuid4().hex[:10]}"
        with (
            patch(
                "app.services.advertisement_service.verify_razorpay_payment_signature",
                return_value=True,
            ),
            patch(
                "app.services.advertisement_service.fetch_razorpay_payment",
                return_value={
                    "id": rzp_payment_id,
                    "order_id": rzp_order_id,
                    "status": "captured",
                    "amount": 120000,
                    "currency": "INR",
                    "method": "upi",
                },
            ),
        ):
            verify_res = client.post(
                f"/api/v1/advertisements/guest/{ad_id}/payment/verify",
                headers=guest1_headers,
                json={
                    "razorpay_order_id": rzp_order_id,
                    "razorpay_payment_id": rzp_payment_id,
                    "razorpay_signature": "valid_sig",
                },
            )

        assert verify_res.status_code == 200, verify_res.text
        v_data = verify_res.json()["data"]
        assert v_data["payment_status"] == "PAID"
        assert v_data["show_approval_popup"] is True
        assert "approval" in v_data["popup_message"].lower()
        assert v_data["advertisement"]["status"] == AdvertisementStatus.PENDING_APPROVAL.value
        assert v_data["advertisement"]["is_active"] is False

        # Must NOT show up in active public banner feed yet!
        feed_before = client.get(
            "/api/v1/advertisements",
            headers=guest1_headers,
            params={"active_only": True},
        )
        assert feed_before.status_code == 200
        assert all(item["id"] != ad_id for item in feed_before.json()["data"])

        # Super Admin Guest Payments list shows this ad in PENDING_APPROVAL + PAID
        admin_guest_list = client.get(
            "/api/v1/advertisements/guest/payments",
            headers=root_headers,
        )
        assert admin_guest_list.status_code == 200, admin_guest_list.text
        g_body = admin_guest_list.json()
        assert g_body["summary"]["pending_approval"] >= 1
        assert g_body["summary"]["total_revenue"] >= 1200.0
        matched = next(item for item in g_body["data"] if item["id"] == ad_id)
        assert matched["razorpay_payment_id"] == rzp_payment_id
        assert matched["person_name"] == "Ramesh Jain"
        assert matched["mobile_number"] == "9876543210"

        # Group ads filter must NOT return Guest ads
        group_only_list = client.get(
            "/api/v1/advertisements",
            headers=root_headers,
            params={"advertiser_type": "GROUP", "include_all": True},
        )
        assert group_only_list.status_code == 200
        assert all(item["id"] != ad_id for item in group_only_list.json()["data"])

        # 6. Super Admin approves Guest Ad -> goes LIVE!
        approved_res = client.post(
            f"/api/v1/advertisements/{ad_id}/approve",
            headers=root_headers,
            json={"approve": True},
        )
        assert approved_res.status_code == 200, approved_res.text
        approved_ad = approved_res.json()["data"]
        assert approved_ad["status"] == AdvertisementStatus.APPROVED.value
        assert approved_ad["is_active"] is True

        # Now appears in active banner feed!
        feed_after = client.get(
            "/api/v1/advertisements",
            headers=guest1_headers,
            params={"active_only": True},
        )
        assert feed_after.status_code == 200
        assert any(item["id"] == ad_id for item in feed_after.json()["data"])

        # Guest "My Ads" shows their approved ad
        my_ads = client.get("/api/v1/advertisements/guest/my-ads", headers=guest1_headers)
        assert my_ads.status_code == 200
        assert any(item["id"] == ad_id for item in my_ads.json()["data"])

        # Verify non-payment GUEST_AD_APPROVED notification is not created
        with Session(db_sync_engine) as session:
            notif = session.execute(
                select(Notification).where(
                    Notification.recipient_id == seed_guest_users["guest1_id"],
                    Notification.entity_id == uuid.UUID(ad_id),
                    Notification.notification_type == "GUEST_AD_APPROVED",
                )
            ).scalar_one_or_none()
            assert notif is None

        # Cleanup uploaded R2 test images
        del_res = client.delete(f"/api/v1/advertisements/{ad_id}", headers=root_headers)
        assert del_res.status_code == 200
    finally:
        client.put(
            "/api/v1/advertisements/config",
            headers=root_headers,
            json={"payment_mode": "TEST_BYPASS"},
        )


def test_guest_webhook_failsafe_and_manual_guest_ad(client, seed_guest_users):
    root_headers = _auth(seed_guest_users["root_token"])
    guest1_headers = _auth(seed_guest_users["guest1_token"])

    client.put(
        "/api/v1/advertisements/config",
        headers=root_headers,
        json={"payment_mode": "RAZORPAY"},
    )
    try:
        plans = client.get("/api/v1/advertisements/guest/plans", headers=guest1_headers).json()["data"]
        one_month_plan = next((p for p in plans if p["label"] == "1 Month"), plans[0])
        plan_id = one_month_plan["id"]
        ist_tz = timezone(timedelta(hours=5, minutes=30))
        today_str = datetime.now(ist_tz).date().isoformat()
        order_id = f"order_wh_{uuid.uuid4().hex[:10]}"
        payment_id = f"pay_wh_{uuid.uuid4().hex[:10]}"

        with patch("app.services.advertisement_service.create_razorpay_order") as mock_order:
            mock_order.return_value = {
                "id": order_id,
                "amount": 100000,
                "currency": "INR",
                "status": "created",
            }
            sub = client.post(
                "/api/v1/advertisements/guest/submit",
                headers=guest1_headers,
                data={
                    "person_name": "Webhook Guest",
                    "mobile_number": "9988776655",
                    "title": "Webhook Fail-Safe Ad",
                    "start_date": today_str,
                    "guest_plan_id": plan_id,
                },
                files={
                    "cover_image": ("cover.png", PNG_BYTES, "image/png"),
                    "large_image": ("large.png", PNG_BYTES, "image/png"),
                },
            )
        assert sub.status_code == 201, sub.text
        ad_id = sub.json()["data"]["advertisement"]["id"]

        # Simulate Razorpay webhook when app crashed before /verify
        wh_payload = {
            "event": "payment.captured",
            "event_id": f"evt_{uuid.uuid4().hex[:12]}",
            "payload": {
                "payment": {
                    "entity": {
                        "id": payment_id,
                        "order_id": order_id,
                        "status": "captured",
                        "amount": 100000,
                        "notes": {
                            "workflow": PaymentWorkflow.GUEST_ADVERTISEMENT.value,
                            "advertisement_id": ad_id,
                        },
                    }
                }
            },
        }
        with (
            patch("app.services.payment_service.verify_razorpay_webhook_signature", return_value=True),
            patch(
                "app.services.payment_service.fetch_razorpay_payment",
                return_value={
                    "id": payment_id,
                    "order_id": order_id,
                    "status": "captured",
                    "amount": 100000,
                    "currency": "INR",
                    "method": "card",
                },
            ),
        ):
            wh_res = client.post(
                "/api/v1/webhooks/razorpay",
                content=json.dumps(wh_payload),
                headers={"X-Razorpay-Signature": "dummy"},
            )
        assert wh_res.status_code == 200, wh_res.text

        # Ad should now be PAID & PENDING_APPROVAL (still inactive until Super Admin approves)
        ad_after = client.get(f"/api/v1/advertisements/{ad_id}").json()["data"]
        assert ad_after["payment_status"] == "PAID"
        assert ad_after["status"] == AdvertisementStatus.PENDING_APPROVAL.value
        assert ad_after["is_active"] is False

        # Super Admin rejects with reason
        rej_res = client.post(
            f"/api/v1/advertisements/{ad_id}/approve",
            headers=root_headers,
            json={"approve": False, "rejection_reason": "Incomplete business details"},
        )
        assert rej_res.status_code == 200
        assert rej_res.json()["data"]["status"] == AdvertisementStatus.REJECTED.value
        assert rej_res.json()["data"]["rejection_reason"] == "Incomplete business details"

        # Super Admin creates Manual Guest Ad with adjusted custom amount
        manual_res = client.post(
            "/api/v1/advertisements/guest/manual",
            headers=root_headers,
            data={
                "person_name": "Offline Guest",
                "mobile_number": "9111222333",
                "title": "Discounted Manual Guest Ad",
                "start_date": today_str,
                "guest_plan_id": plan_id,
                "custom_amount": "750.00",
                "payment_method": "CASH",
                "admin_notes": "Special festive discount given by committee",
                "auto_approve": "true",
            },
            files={
                "cover_image": ("cover.png", PNG_BYTES, "image/png"),
            },
        )
        assert manual_res.status_code == 201, manual_res.text
        man_ad = manual_res.json()["data"]
        assert man_ad["advertiser_type"] == "GUEST"
        assert float(man_ad["amount"]) == 750.0
        assert man_ad["payment_status"] == "PAID"
        assert man_ad["status"] == AdvertisementStatus.APPROVED.value
        assert man_ad["is_active"] is True

        # Cleanup uploaded R2 test images
        assert client.delete(f"/api/v1/advertisements/{ad_id}", headers=root_headers).status_code == 200
        assert client.delete(f"/api/v1/advertisements/{man_ad['id']}", headers=root_headers).status_code == 200
    finally:
        client.put(
            "/api/v1/advertisements/config",
            headers=root_headers,
            json={"payment_mode": "TEST_BYPASS"},
        )
