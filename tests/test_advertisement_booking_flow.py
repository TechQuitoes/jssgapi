"""Tests for unified role-based Advertisement plans, TEST_BYPASS & RAZORPAY modes,
standalone image upload, approval gating, and /my history endpoint."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.core.constants import AdvertisementStatus, RoleName
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models.group import SocialGroup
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
def seed_roles_world(db_sync_engine):
    with Session(db_sync_engine) as session:
        roles = {
            r.name: r
            for r in session.execute(
                select(Role).where(
                    Role.name.in_(
                        [
                            RoleName.SUPER_ADMIN.value,
                            RoleName.GROUP_ADMIN.value,
                            RoleName.MEMBER.value,
                            RoleName.GUEST.value,
                        ]
                    )
                )
            ).scalars()
        }
        group = SocialGroup(
            name=f"Booking Flow Group {uuid.uuid4().hex[:6]}",
            status="ACTIVE",
            is_active=True,
        )
        session.add(group)
        await_flush = group
        session.flush()

        pw = hash_password("TestPass123!")
        root = User(
            phone_number=f"+919{uuid.uuid4().int % 1000000000:09d}",
            full_name="Booking Super Admin",
            password_hash=pw,
            is_active=True,
            is_phone_verified=True,
            role_id=roles[RoleName.SUPER_ADMIN.value].id,
        )
        group_admin = User(
            phone_number=f"+919{uuid.uuid4().int % 1000000000:09d}",
            full_name="Booking Group Admin",
            password_hash=pw,
            is_active=True,
            is_phone_verified=True,
            role_id=roles[RoleName.GROUP_ADMIN.value].id,
            group_id=await_flush.id,
        )
        member = User(
            phone_number=f"+919{uuid.uuid4().int % 1000000000:09d}",
            full_name="Booking Member",
            password_hash=pw,
            is_active=True,
            is_phone_verified=True,
            role_id=roles[RoleName.MEMBER.value].id,
            group_id=await_flush.id,
        )
        guest = User(
            phone_number=f"+919{uuid.uuid4().int % 1000000000:09d}",
            full_name="Booking Guest",
            password_hash=pw,
            is_active=True,
            is_phone_verified=True,
            role_id=roles[RoleName.GUEST.value].id,
        )
        session.add_all([root, group_admin, member, guest])
        session.commit()

        return {
            "group_id": str(group.id),
            "group_name": group.name,
            "root_id": root.id,
            "root_token": create_access_token(subject=str(root.id)),
            "ga_id": group_admin.id,
            "ga_token": create_access_token(subject=str(group_admin.id)),
            "member_id": member.id,
            "member_token": create_access_token(subject=str(member.id)),
            "guest_id": guest.id,
            "guest_token": create_access_token(subject=str(guest.id)),
        }


def test_role_based_plans_for_guest_member_group_admin_super_admin(
    client, seed_roles_world
):
    root_h = _auth(seed_roles_world["root_token"])
    ga_h = _auth(seed_roles_world["ga_token"])
    member_h = _auth(seed_roles_world["member_token"])
    guest_h = _auth(seed_roles_world["guest_token"])

    # 1. Guest gets Guest plans (separate from ALL/Group plans)
    guest_res = client.get(
        "/api/v1/advertisements/subscription-durations", headers=guest_h
    )
    assert guest_res.status_code == 200, guest_res.text
    guest_plans = guest_res.json()["data"]
    assert len(guest_plans) >= 3
    assert all(p["target_role"] == "GUEST" for p in guest_plans)
    assert [float(p["price"]) for p in guest_plans[:3]] == [1000.0, 1800.0, 2500.0]

    # 2. Before role-specific plans exist, Member and Group Admin fall back to ALL plans
    m_before = client.get(
        "/api/v1/advertisements/subscription-durations", headers=member_h
    )
    assert m_before.status_code == 200
    assert all(p["target_role"] == "ALL" for p in m_before.json()["data"])

    # 3. Non-Super Admin cannot create plans or query another role's plans
    assert (
        client.post(
            "/api/v1/advertisements/plans",
            headers=member_h,
            json={
                "target_role": "MEMBER",
                "label": "Hack",
                "duration_type": "MONTHS",
                "duration_value": 1,
                "price": 1,
            },
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/v1/advertisements/subscription-durations",
            headers=member_h,
            params={"role": "SUPER_ADMIN"},
        ).status_code
        == 403
    )

    # 4. Super Admin creates dedicated MEMBER & GROUP_ADMIN & SUPER_ADMIN plans
    m_plan = client.post(
        "/api/v1/advertisements/plans",
        headers=root_h,
        json={
            "target_role": "MEMBER",
            "label": "Member Promo 1M",
            "description": "Special member rate",
            "duration_type": "MONTHS",
            "duration_value": 1,
            "price": 799.0,
            "is_default": True,
        },
    )
    assert m_plan.status_code == 201, m_plan.text
    m_plan_id = m_plan.json()["data"]["id"]

    ga_plan = client.post(
        "/api/v1/advertisements/plans",
        headers=root_h,
        json={
            "target_role": "GROUP_ADMIN",
            "label": "Group Admin 2M",
            "duration_type": "MONTHS",
            "duration_value": 2,
            "price": 1499.0,
            "is_default": True,
        },
    )
    assert ga_plan.status_code == 201, ga_plan.text
    ga_plan_id = ga_plan.json()["data"]["id"]

    sa_plan = client.post(
        "/api/v1/advertisements/plans",
        headers=root_h,
        json={
            "target_role": "SUPER_ADMIN",
            "label": "Super Admin 1M",
            "duration_type": "MONTHS",
            "duration_value": 1,
            "price": 499.0,
            "is_default": True,
        },
    )
    assert sa_plan.status_code == 201, sa_plan.text
    sa_plan_id = sa_plan.json()["data"]["id"]

    try:
        # Each role sees ONLY its own configured plans
        m_after = client.get(
            "/api/v1/advertisements/subscription-durations", headers=member_h
        ).json()["data"]
        assert [p["id"] for p in m_after] == [m_plan_id]
        assert float(m_after[0]["price"]) == 799.0

        ga_after = client.get(
            "/api/v1/advertisements/subscription-durations", headers=ga_h
        ).json()["data"]
        assert [p["id"] for p in ga_after] == [ga_plan_id]
        assert float(ga_after[0]["price"]) == 1499.0

        sa_after = client.get(
            "/api/v1/advertisements/subscription-durations", headers=root_h
        ).json()["data"]
        assert [p["id"] for p in sa_after] == [sa_plan_id]
        assert float(sa_after[0]["price"]) == 499.0

        # Guest plans remain untouched!
        guest_after = client.get(
            "/api/v1/advertisements/subscription-durations", headers=guest_h
        ).json()["data"]
        assert all(p["target_role"] == "GUEST" for p in guest_after)

        # Member cannot spoof Super Admin's cheaper plan on submission
        spoof = client.post(
            "/api/v1/advertisements/submit",
            headers=member_h,
            json={
                "title": "Spoof Plan Attempt",
                "plan_id": sa_plan_id,
                "cover_image_url": "https://example.com/c.png",
            },
        )
        assert spoof.status_code == 403
    finally:
        client.delete(f"/api/v1/advertisements/plans/{m_plan_id}", headers=root_h)
        client.delete(f"/api/v1/advertisements/plans/{ga_plan_id}", headers=root_h)
        client.delete(f"/api/v1/advertisements/plans/{sa_plan_id}", headers=root_h)


def test_test_bypass_booking_upload_approval_my_and_carousel_flow(
    client, seed_roles_world, db_sync_engine
):
    root_h = _auth(seed_roles_world["root_token"])
    member_h = _auth(seed_roles_world["member_token"])
    guest_h = _auth(seed_roles_world["guest_token"])

    # Ensure TEST_BYPASS mode is active
    cfg_get = client.get("/api/v1/advertisements/config", headers=member_h)
    assert cfg_get.status_code == 200
    assert cfg_get.json()["data"]["payment_mode"] == "TEST_BYPASS"
    assert cfg_get.json()["data"]["razorpay_enabled"] is False

    # Non-admin cannot change config
    assert (
        client.put(
            "/api/v1/advertisements/config",
            headers=member_h,
            json={"payment_mode": "RAZORPAY"},
        ).status_code
        == 403
    )

    # Step 2: Member uploads cover & large image via standalone upload endpoint
    cover_up = client.post(
        "/api/v1/advertisements/upload-image",
        headers=member_h,
        data={"image_type": "cover"},
        files={"file": ("cover.png", PNG_BYTES, "image/png")},
    )
    assert cover_up.status_code == 201, cover_up.text
    cover_url = cover_up.json()["data"]["cover_image_url"]
    assert cover_url

    large_up = client.post(
        "/api/v1/advertisements/upload-image",
        headers=member_h,
        data={"image_type": "large"},
        files={"file": ("large.png", PNG_BYTES, "image/png")},
    )
    assert large_up.status_code == 201, large_up.text
    large_url = large_up.json()["data"]["large_image_url"]
    assert large_url

    # Step 3: Member submits ad without group_id (optional!) in TEST_BYPASS mode
    ist_tz = timezone(timedelta(hours=5, minutes=30))
    today_str = datetime.now(ist_tz).date().isoformat()
    member_plans = client.get(
        "/api/v1/advertisements/subscription-durations", headers=member_h
    ).json()["data"]
    chosen_plan = member_plans[0]

    sub1 = client.post(
        "/api/v1/advertisements/submit",
        headers=member_h,
        json={
            "title": "Member Diwali Jewellery Offer",
            "person_name": "Karan Jain",
            "mobile_number": "9876543210",
            "start_date": today_str,
            "plan_id": chosen_plan["id"],
            "cover_image_url": cover_url,
            "large_image_url": large_url,
        },
    )
    assert sub1.status_code == 201, sub1.text
    s1 = sub1.json()["data"]
    ad1 = s1["advertisement"]
    ad1_id = ad1["id"]

    assert s1["payment_mode"] == "TEST_BYPASS"
    assert s1["payment_required"] is False
    assert s1["show_approval_popup"] is True
    assert ad1["status"] == AdvertisementStatus.PENDING_APPROVAL.value
    assert ad1["is_active"] is False
    assert ad1["payment_status"] == "TEST_BYPASS"
    assert ad1["advertiser_type"] == "MEMBER"
    assert ad1["group_id"] is None
    assert ad1["end_date"] is not None

    # Member books a SECOND ad (with optional group_id provided) via /test-submit multipart
    sub2 = client.post(
        "/api/v1/advertisements/test-submit",
        headers=member_h,
        data={
            "title": "Member Group Event Promo",
            "person_name": "Karan Jain",
            "mobile_number": "9876543210",
            "start_date": today_str,
            "group_id": seed_roles_world["group_id"],
            "subscription_months": "2",
        },
        files={
            "cover_image": ("cover2.png", PNG_BYTES, "image/png"),
            "large_image": ("large2.png", PNG_BYTES, "image/png"),
        },
    )
    assert sub2.status_code == 201, sub2.text
    ad2 = sub2.json()["data"]["advertisement"]
    ad2_id = ad2["id"]
    assert ad2["group_id"] == seed_roles_world["group_id"]
    assert ad2["group_name"] == seed_roles_world["group_name"]
    assert ad2["status"] == AdvertisementStatus.PENDING_APPROVAL.value
    assert ad2["is_active"] is False

    # Guest submits via /submit in TEST_BYPASS mode too
    guest_plans = client.get(
        "/api/v1/advertisements/subscription-durations", headers=guest_h
    ).json()["data"]
    sub_guest = client.post(
        "/api/v1/advertisements/submit",
        headers=guest_h,
        json={
            "title": "Guest Test Bypass Banner",
            "person_name": "Guest User",
            "mobile_number": "9988776655",
            "start_date": today_str,
            "plan_id": guest_plans[0]["id"],
            "cover_image_url": cover_url,
            "large_image_url": large_url,
        },
    )
    assert sub_guest.status_code == 201, sub_guest.text
    ad_guest_id = sub_guest.json()["data"]["advertisement"]["id"]

    # Pending ads MUST NOT appear in GET /api/v1/advertisements (even without active_only!)
    for hdrs in (member_h, guest_h, root_h):
        carousel = client.get("/api/v1/advertisements", headers=hdrs).json()["data"]
        carousel_ids = {item["id"] for item in carousel}
        assert ad1_id not in carousel_ids
        assert ad2_id not in carousel_ids
        assert ad_guest_id not in carousel_ids

    # Super Admin Pending Queue shows all 3 pending ads
    pending_res = client.get("/api/v1/advertisements/pending", headers=root_h)
    assert pending_res.status_code == 200
    pending_ids = {item["id"] for item in pending_res.json()["data"]}
    assert {ad1_id, ad2_id, ad_guest_id} <= pending_ids

    # Member's /my endpoint returns both of Member's pending ads (not Guest's!)
    my_res = client.get("/api/v1/advertisements/my", headers=member_h)
    assert my_res.status_code == 200
    my_ids = {item["id"] for item in my_res.json()["data"]}
    assert {ad1_id, ad2_id} <= my_ids
    assert ad_guest_id not in my_ids

    # Super Admin approves ad1 and rejects ad2 with reason
    app1 = client.post(
        f"/api/v1/advertisements/{ad1_id}/approve",
        headers=root_h,
        json={"approve": True},
    )
    assert app1.status_code == 200, app1.text
    assert app1.json()["data"]["status"] == AdvertisementStatus.APPROVED.value
    assert app1.json()["data"]["is_active"] is True

    rej2 = client.post(
        f"/api/v1/advertisements/{ad2_id}/approve",
        headers=root_h,
        json={"approve": False, "rejection_reason": "Low resolution banner"},
    )
    assert rej2.status_code == 200, rej2.text
    assert rej2.json()["data"]["status"] == AdvertisementStatus.REJECTED.value
    assert rej2.json()["data"]["is_active"] is False
    assert rej2.json()["data"]["rejection_reason"] == "Low resolution banner"

    # Now ad1 appears in live carousel, ad2 & ad_guest do NOT!
    live_ids = {
        item["id"]
        for item in client.get("/api/v1/advertisements", headers=member_h).json()["data"]
    }
    assert ad1_id in live_ids
    assert ad2_id not in live_ids
    assert ad_guest_id not in live_ids

    # Member /my reflects both APPROVED and REJECTED with reason
    my_after = client.get("/api/v1/advertisements/my", headers=member_h).json()["data"]
    by_id = {item["id"]: item for item in my_after}
    assert by_id[ad1_id]["status"] == "APPROVED"
    assert by_id[ad2_id]["status"] == "REJECTED"
    assert by_id[ad2_id]["rejection_reason"] == "Low resolution banner"

    # Notifications persisted for Member on approve + reject
    with Session(db_sync_engine) as session:
        notifs = session.execute(
            select(Notification).where(
                Notification.recipient_id == seed_roles_world["member_id"],
                Notification.entity_id.in_([uuid.UUID(ad1_id), uuid.UUID(ad2_id)]),
            )
        ).scalars().all()
        assert {n.notification_type for n in notifs} >= {"AD_APPROVED", "AD_REJECTED"}

    # Cleanup
    for aid in (ad1_id, ad2_id, ad_guest_id):
        assert client.delete(f"/api/v1/advertisements/{aid}", headers=root_h).status_code == 200


def test_razorpay_mode_blocks_test_bypass_and_gates_approval(client, seed_roles_world):
    root_h = _auth(seed_roles_world["root_token"])
    member_h = _auth(seed_roles_world["member_token"])

    # Switch to RAZORPAY mode
    cfg_res = client.put(
        "/api/v1/advertisements/config",
        headers=root_h,
        json={"payment_mode": "RAZORPAY"},
    )
    assert cfg_res.status_code == 200
    assert cfg_res.json()["data"]["payment_mode"] == "RAZORPAY"
    assert cfg_res.json()["data"]["razorpay_enabled"] is True

    ad_id: str | None = None
    try:
        # Calling /test-submit as Member while RAZORPAY mode is active must be rejected
        blocked = client.post(
            "/api/v1/advertisements/test-submit",
            headers=member_h,
            json={
                "title": "Bypass Attempt",
                "cover_image_url": "https://example.com/c.png",
            },
        )
        assert blocked.status_code == 403

        # Normal /submit initiates Razorpay order and sets status=DRAFT
        order_id = f"order_mem_{uuid.uuid4().hex[:10]}"
        pay_id = f"pay_mem_{uuid.uuid4().hex[:10]}"
        with patch("app.services.advertisement_service.create_razorpay_order") as mock_order:
            mock_order.return_value = {
                "id": order_id,
                "amount": 200000,
                "currency": "INR",
                "status": "created",
            }
            sub = client.post(
                "/api/v1/advertisements/submit",
                headers=member_h,
                json={
                    "title": "Member Paid Ad",
                    "person_name": "Member Payer",
                    "mobile_number": "9876501234",
                    "subscription_months": 1,
                    "cover_image_url": "https://example.com/cover.png",
                    "large_image_url": "https://example.com/large.png",
                },
            )
        assert sub.status_code == 201, sub.text
        s_data = sub.json()["data"]
        ad_id = s_data["advertisement"]["id"]
        assert s_data["payment_mode"] == "RAZORPAY"
        assert s_data["payment_required"] is True
        assert s_data["payment"]["razorpay_order_id"] == order_id
        assert s_data["advertisement"]["status"] == AdvertisementStatus.DRAFT.value
        assert s_data["advertisement"]["is_active"] is False

        # Cannot approve unpaid DRAFT ad
        assert (
            client.post(
                f"/api/v1/advertisements/{ad_id}/approve",
                headers=root_h,
                json={"approve": True},
            ).status_code
            == 400
        )

        # Verify payment -> moves to PENDING_APPROVAL (NOT active yet!)
        with (
            patch(
                "app.services.advertisement_service.verify_razorpay_payment_signature",
                return_value=True,
            ),
            patch(
                "app.services.advertisement_service.fetch_razorpay_payment",
                return_value={
                    "id": pay_id,
                    "order_id": order_id,
                    "status": "captured",
                    "amount": 200000,
                    "currency": "INR",
                    "method": "upi",
                },
            ),
        ):
            ver = client.post(
                f"/api/v1/advertisements/{ad_id}/payment/verify",
                headers=member_h,
                json={
                    "razorpay_order_id": order_id,
                    "razorpay_payment_id": pay_id,
                    "razorpay_signature": "sig_ok",
                },
            )
        assert ver.status_code == 200, ver.text
        v_data = ver.json()["data"]
        assert v_data["payment_status"] == "PAID"
        assert v_data["show_approval_popup"] is True
        assert (
            v_data["advertisement"]["status"]
            == AdvertisementStatus.PENDING_APPROVAL.value
        )
        assert v_data["advertisement"]["is_active"] is False

        # Approve -> now live!
        app_res = client.post(
            f"/api/v1/advertisements/{ad_id}/approve",
            headers=root_h,
            json={"approve": True},
        )
        assert app_res.status_code == 200
        assert app_res.json()["data"]["status"] == AdvertisementStatus.APPROVED.value
        assert app_res.json()["data"]["is_active"] is True
    finally:
        if ad_id:
            client.delete(f"/api/v1/advertisements/{ad_id}", headers=root_h)
        client.put(
            "/api/v1/advertisements/config",
            headers=root_h,
            json={"payment_mode": "TEST_BYPASS"},
        )
