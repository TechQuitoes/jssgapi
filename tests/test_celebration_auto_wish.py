"""Tests for Celebration Auto-Wish System, Settings API, Dynamic Templates, and Cron."""

from __future__ import annotations

import json
import time
from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.core.security import create_access_token, hash_password
from app.integrations.whatsapp import (
    WhatsAppSendResult,
    normalize_whatsapp_phone,
    send_whatsapp_template_message,
)
from app.main import app
from app.models.celebration_wish_log import CelebrationWishLog
from app.models.member import Member
from app.models.notification import DeviceToken, Notification
from app.models.user import Role, User
from app.services.celebration_service import (
    DEFAULT_CELEBRATION_SETTINGS,
    clear_celebration_cache,
    format_anniversary_messages,
    format_birthday_messages,
)
from app.workers.celebration_scheduler import (
    CelebrationScheduler,
    is_within_schedule_window,
)

PASSWORD = "StrongPass123!"
IST = ZoneInfo("Asia/Kolkata")

_created_member_ids: list[str] = []
_created_user_ids: list[UUID] = []


def _psycopg_url() -> str:
    return get_settings().database_url.replace(
        "postgresql+asyncpg://", "postgresql+psycopg2://"
    )


def _next_phone() -> str:
    return f"+917{str(time.time_ns())[-9:]}"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def tokens():
    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    try:
        with Session(engine) as session:
            super_role = session.execute(
                select(Role).where(Role.name == "SUPER_ADMIN")
            ).scalar_one()
            group_role = session.execute(
                select(Role).where(Role.name == "GROUP_ADMIN")
            ).scalar_one()
            member_role = session.execute(
                select(Role).where(Role.name == "MEMBER")
            ).scalar_one()

            super_user = User(
                phone_number=_next_phone(),
                password_hash=hash_password(PASSWORD),
                full_name="Celebration Super Admin",
                is_active=True,
                is_email_verified=True,
                is_phone_verified=True,
                role_id=super_role.id,
            )
            group_user = User(
                phone_number=_next_phone(),
                password_hash=hash_password(PASSWORD),
                full_name="Celebration Group Admin",
                is_active=True,
                is_email_verified=True,
                is_phone_verified=True,
                role_id=group_role.id,
            )
            member_user = User(
                phone_number=_next_phone(),
                password_hash=hash_password(PASSWORD),
                full_name="Celebration Regular Member",
                is_active=True,
                is_email_verified=True,
                is_phone_verified=True,
                role_id=member_role.id,
            )
            session.add_all([super_user, group_user, member_user])
            session.commit()
            for u in (super_user, group_user, member_user):
                session.refresh(u)
                _created_user_ids.append(u.id)

            return {
                "super": {
                    "Authorization": (
                        f"Bearer {create_access_token(subject=str(super_user.id))}"
                    )
                },
                "group": {
                    "Authorization": (
                        f"Bearer {create_access_token(subject=str(group_user.id))}"
                    )
                },
                "member": {
                    "Authorization": (
                        f"Bearer {create_access_token(subject=str(member_user.id))}"
                    )
                },
                "super_user_id": super_user.id,
            }
    finally:
        engine.dispose()


@pytest.fixture(scope="module", autouse=True)
def _cleanup_all(tokens):
    yield
    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    try:
        with Session(engine) as session:
            if _created_member_ids:
                m_uuids = [UUID(mid) for mid in _created_member_ids]
                session.execute(
                    delete(CelebrationWishLog).where(
                        CelebrationWishLog.member_id.in_(m_uuids)
                    )
                )
                session.execute(
                    delete(Notification).where(
                        Notification.entity_type == "celebration",
                        Notification.entity_id.in_(m_uuids),
                    )
                )
                session.execute(delete(Member).where(Member.id.in_(m_uuids)))
            if _created_user_ids:
                session.execute(
                    delete(DeviceToken).where(
                        DeviceToken.user_id.in_(_created_user_ids)
                    )
                )
                session.execute(
                    delete(Notification).where(
                        Notification.recipient_id.in_(_created_user_ids)
                    )
                )
                session.execute(delete(User).where(User.id.in_(_created_user_ids)))
            session.commit()
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def _reset_settings_after_test(client: TestClient, tokens: dict):
    yield
    client.put(
        "/api/v1/celebrations/settings",
        headers=tokens["super"],
        json=DEFAULT_CELEBRATION_SETTINGS,
    )
    clear_celebration_cache()


def _create_member(client: TestClient, auth: dict, **fields) -> dict:
    payload = {
        "full_name": f"Celebration User {str(time.time_ns())[-6:]}",
        "mobile_number": _next_phone(),
        **fields,
    }
    response = client.post("/api/v1/members", json=payload, headers=auth)
    assert response.status_code in (200, 201), response.text
    member = response.json()["data"]
    _created_member_ids.append(member["id"])
    return member


# ----------------------------------------------------------------------
# Pure unit tests: templates, NA fallback, phone normalization, schedule
# ----------------------------------------------------------------------


def test_template_formatting_and_na_fallbacks():
    from app.schemas.celebration import CelebrationSettingsOut

    cfg = CelebrationSettingsOut(**DEFAULT_CELEBRATION_SETTINGS)

    # Normal member birthday
    hi, en = format_birthday_messages(
        cfg,
        occasion="member_birthday",
        member_name="Ramesh Jain",
        spouse_name="Sunita Jain",
        group_name="JSSG Indore",
    )
    assert "प्रिय Ramesh Jain जी" in hi
    assert "Dear Ramesh Jain ji" in en

    # Spouse birthday with "NA" spouse_name must gracefully fall back without "NA"
    hi_na, en_na = format_birthday_messages(
        cfg,
        occasion="spouse_birthday",
        member_name="Ramesh Jain",
        spouse_name="NA",
        group_name=None,
    )
    assert "NA" not in hi_na
    assert "NA" not in en_na
    assert "प्रिय जीवनसाथी जी" in hi_na
    assert "Dear Member ji" in en_na

    # Anniversary with valid couple and custom template placeholders
    custom_cfg = cfg.model_copy(
        update={
            "anniversary_template_hi": (
                "शुभ {years}वीं वर्षगांठ {names} ({group_name})"
            ),
            "anniversary_template_en": (
                "Happy {years} years {names} from {group_name}"
            ),
        }
    )
    ann_hi, ann_en = format_anniversary_messages(
        custom_cfg,
        member_name="Ramesh Jain",
        spouse_name="Sunita Jain",
        years=12,
        group_name="JSSG Bhopal",
    )
    assert ann_hi == "शुभ 12वीं वर्षगांठ Ramesh Jain & Sunita Jain (JSSG Bhopal)"
    assert ann_en == "Happy 12 years Ramesh Jain & Sunita Jain from JSSG Bhopal"

    # Anniversary with spouse_name == "NA" drops "& NA"
    ann_na_hi, ann_na_en = format_anniversary_messages(
        cfg,
        member_name="Ramesh Jain",
        spouse_name="N/A",
        years=5,
        group_name=None,
    )
    assert "N/A" not in ann_na_hi
    assert "N/A" not in ann_na_en
    assert "प्रिय Ramesh Jain जी" in ann_na_hi
    assert "Dear Ramesh Jain ji" in ann_na_en


def test_whatsapp_phone_normalization_and_unconfigured():
    assert normalize_whatsapp_phone("+91 98765-43210") == "919876543210"
    assert normalize_whatsapp_phone("9876543210") == "919876543210"
    assert normalize_whatsapp_phone("09876543210") == "919876543210"
    assert normalize_whatsapp_phone("NA") is None
    assert normalize_whatsapp_phone("  ") is None
    assert normalize_whatsapp_phone(None) is None


@pytest.mark.asyncio
async def test_whatsapp_send_skips_when_unconfigured_and_sends_when_configured():
    with patch("app.integrations.whatsapp.whatsapp_configured", return_value=False):
        res = await send_whatsapp_template_message(
            "+919876543210", template_name="jssg_birthday_wish"
        )
        assert res.success is False
        assert res.skipped is True

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"messages": [{"id": "wamid.test123"}]}

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False
    mock_client.post.return_value = mock_response

    with (
        patch("app.integrations.whatsapp.whatsapp_configured", return_value=True),
        patch("app.integrations.whatsapp.get_settings") as mock_settings,
        patch(
            "app.integrations.whatsapp.httpx.AsyncClient",
            return_value=mock_client,
        ),
    ):
        mock_settings.return_value.whatsapp_api_base_url = "https://graph.facebook.com"
        mock_settings.return_value.whatsapp_api_version = "v21.0"
        mock_settings.return_value.whatsapp_phone_number_id = "123456789"
        mock_settings.return_value.whatsapp_access_token = "wa_secret_token"
        mock_settings.return_value.whatsapp_template_language = "hi"
        mock_settings.return_value.whatsapp_timeout_seconds = 5.0

        res = await send_whatsapp_template_message(
            "+919876543210",
            template_name="jssg_birthday_wish",
            body_parameters=["Ramesh Jain"],
        )
        assert res.success is True
        assert res.message_id == "wamid.test123"
        sent_json = mock_client.post.call_args.kwargs["json"]
        assert sent_json["to"] == "919876543210"
        assert sent_json["template"]["name"] == "jssg_birthday_wish"


def test_ist_schedule_window():
    dt_0759 = datetime(2026, 12, 8, 7, 59, tzinfo=IST)
    dt_0800 = datetime(2026, 12, 8, 8, 0, tzinfo=IST)
    dt_0814 = datetime(2026, 12, 8, 8, 14, tzinfo=IST)
    dt_0815 = datetime(2026, 12, 8, 8, 15, tzinfo=IST)

    assert is_within_schedule_window(dt_0759, "08:00") is False
    assert is_within_schedule_window(dt_0800, "08:00") is True
    assert is_within_schedule_window(dt_0814, "08:00") is True
    assert is_within_schedule_window(dt_0815, "08:00") is False


# ----------------------------------------------------------------------
# Admin Settings API + Manual Wishes API
# ----------------------------------------------------------------------


def test_celebration_settings_admin_only_and_defaults(
    client: TestClient, tokens: dict
):
    assert client.get("/api/v1/celebrations/settings").status_code == 401
    assert (
        client.get(
            "/api/v1/celebrations/settings", headers=tokens["member"]
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/v1/celebrations/settings", headers=tokens["group"]
        ).status_code
        == 403
    )
    assert (
        client.put(
            "/api/v1/celebrations/settings",
            headers=tokens["group"],
            json={"auto_wish_enabled": False},
        ).status_code
        == 403
    )

    res = client.get("/api/v1/celebrations/settings", headers=tokens["super"])
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["auto_wish_enabled"] is True
    assert data["auto_wish_time"] == "08:00"
    assert data["send_via_whatsapp"] is True
    assert data["send_via_push_notification"] is True
    assert "{name}" in data["birthday_template_hi"]
    assert "{names}" in data["anniversary_template_en"]

    # Validation check for invalid auto_wish_time
    bad = client.put(
        "/api/v1/celebrations/settings",
        headers=tokens["super"],
        json={"auto_wish_time": "25:99"},
    )
    assert bad.status_code == 422


def test_manual_celebrations_include_messages_and_phones_even_when_autowish_off(
    client: TestClient, tokens: dict
):
    target = date(2026, 6, 15)
    member_phone = _next_phone()
    spouse_phone = _next_phone()
    member = _create_member(
        client,
        tokens["super"],
        full_name="Manual Wish Member",
        mobile_number=member_phone,
        date_of_birth="1990-06-15",
        spouse_name="Manual Wish Spouse",
        spouse_mobile=spouse_phone,
        anniversary_date="2015-06-15",
    )

    # Turn OFF auto_wish_enabled and customize templates
    upd = client.put(
        "/api/v1/celebrations/settings",
        headers=tokens["super"],
        json={
            "auto_wish_enabled": False,
            "birthday_template_hi": "कस्टम जन्मदिन बधाई {name} जी ({group_name})!",
            "birthday_template_en": "Custom Birthday {name} ji ({group_name})!",
            "anniversary_template_hi": "कस्टम वर्षगांठ {names} ({years} साल)",
            "anniversary_template_en": "Custom Anniversary {names} ({years} yrs)",
        },
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["data"]["auto_wish_enabled"] is False

    # Birthdays endpoint must still format wishes and include phone numbers
    b_res = client.get(
        f"/api/v1/celebrations/birthdays?date={target.isoformat()}",
        headers=tokens["member"],
    )
    assert b_res.status_code == 200, b_res.text
    b_item = next(
        (i for i in b_res.json()["data"] if i["member"]["id"] == member["id"]),
        None,
    )
    assert b_item is not None
    assert b_item["member"]["phone_number"] == member_phone
    assert b_item["spouse"]["phone_number"] == spouse_phone
    assert (
        b_item["wish_message_hi"]
        == "कस्टम जन्मदिन बधाई Manual Wish Member जी (JSSG Unity Group)!"
    )
    assert (
        b_item["wish_message_en"]
        == "Custom Birthday Manual Wish Member ji (JSSG Unity Group)!"
    )

    # Anniversaries endpoint must format {names} and {years}
    a_res = client.get(
        f"/api/v1/celebrations/anniversaries?date={target.isoformat()}",
        headers=tokens["member"],
    )
    assert a_res.status_code == 200, a_res.text
    a_item = next(
        (i for i in a_res.json()["data"] if i["member"]["id"] == member["id"]),
        None,
    )
    assert a_item is not None
    assert a_item["member"]["phone_number"] == member_phone
    assert a_item["spouse"]["phone_number"] == spouse_phone
    assert (
        a_item["wish_message_hi"]
        == "कस्टम वर्षगांठ Manual Wish Member & Manual Wish Spouse (11 साल)"
    )
    assert (
        a_item["wish_message_en"]
        == "Custom Anniversary Manual Wish Member & Manual Wish Spouse (11 yrs)"
    )


# ----------------------------------------------------------------------
# Auto-Wish Execution, Push, In-App Notification, WhatsApp, and Dedup Logs
# ----------------------------------------------------------------------


def test_auto_wish_skips_when_disabled_and_sends_once_when_enabled(
    client: TestClient, tokens: dict
):
    target = date(2026, 7, 20)
    member_phone = _next_phone()
    member = _create_member(
        client,
        tokens["super"],
        full_name="AutoWish Birthday Person",
        mobile_number=member_phone,
        date_of_birth="1992-07-20",
        spouse_name="AutoWish Partner",
        anniversary_date="2018-07-20",
    )

    # Register a User account + DeviceToken matching this member
    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    with Session(engine) as session:
        member_role = session.execute(
            select(Role).where(Role.name == "MEMBER")
        ).scalar_one()
        user = User(
            phone_number=member_phone,
            password_hash=hash_password(PASSWORD),
            full_name="AutoWish Birthday Person",
            is_active=True,
            is_phone_verified=True,
            role_id=member_role.id,
        )
        session.add(user)
        session.flush()
        session.execute(
            Member.__table__.update()
            .where(Member.id == UUID(member["id"]))
            .values(user_id=user.id)
        )
        dt = DeviceToken(
            user_id=user.id,
            token=f"fcm-autowish-test-{time.time_ns()}",
            platform="android",
            is_active=True,
        )
        session.add(dt)
        session.commit()
        user_id = user.id
        _created_user_ids.append(user_id)
    engine.dispose()
    user_headers = {
        "Authorization": f"Bearer {create_access_token(subject=str(user_id))}"
    }

    # 1. Disable auto_wish_enabled -> must skip completely
    client.put(
        "/api/v1/celebrations/settings",
        headers=tokens["super"],
        json={"auto_wish_enabled": False},
    )
    skip_res = client.post(
        "/api/v1/celebrations/auto-wish/run",
        headers=tokens["super"],
        json={"date": target.isoformat()},
    )
    assert skip_res.status_code == 200, skip_res.text
    skip_data = skip_res.json()["data"]
    assert skip_data["skipped"] is True
    assert skip_data["processed"] == 0

    # 2. Enable auto_wish_enabled -> send FCM Push + In-App + WhatsApp
    client.put(
        "/api/v1/celebrations/settings",
        headers=tokens["super"],
        json={
            "auto_wish_enabled": True,
            "send_via_whatsapp": True,
            "send_via_push_notification": True,
        },
    )

    with (
        patch(
            "app.integrations.firebase.send_fcm_push_async",
            new_callable=AsyncMock,
            return_value=True,
        ) as mock_fcm,
        patch(
            "app.services.celebration_auto_wish_service.send_celebration_whatsapp_wish",
            new_callable=AsyncMock,
            return_value=WhatsAppSendResult(success=True, message_id="wamid.ok"),
        ) as mock_wa,
    ):
        run1 = client.post(
            "/api/v1/celebrations/auto-wish/run",
            headers=tokens["super"],
            json={"date": target.isoformat()},
        )
        assert run1.status_code == 200, run1.text
        data1 = run1.json()["data"]
        assert data1["skipped"] is False
        assert data1["processed"] >= 2  # member_birthday + anniversary
        assert data1["push_sent_count"] >= 2
        assert data1["in_app_saved_count"] >= 2
        assert data1["whatsapp_sent_count"] >= 2
        assert mock_fcm.call_count >= 2
        assert mock_wa.call_count >= 2

        # Verify FCM payload has category='celebration' and BIRTHDAY / ANNIVERSARY
        fcm_types = {
            call.kwargs["data"]["notification_type"]
            for call in mock_fcm.call_args_list
        }
        fcm_categories = {
            call.kwargs["data"]["category"] for call in mock_fcm.call_args_list
        }
        assert fcm_types == {"BIRTHDAY", "ANNIVERSARY"}
        assert fcm_categories == {"celebration"}

        # 3. Second run on SAME day -> must skip duplicates!
        mock_fcm.reset_mock()
        mock_wa.reset_mock()
        run2 = client.post(
            "/api/v1/celebrations/auto-wish/run",
            headers=tokens["super"],
            json={"date": target.isoformat()},
        )
        assert run2.status_code == 200, run2.text
        data2 = run2.json()["data"]
        assert data2["processed"] == 0
        assert data2["skipped_duplicate"] >= 2
        assert mock_fcm.call_count == 0
        assert mock_wa.call_count == 0

    # 4. Verify In-App notifications saved and readable under category=celebration
    notif_res = client.get(
        "/api/v1/notifications?category=celebration",
        headers=user_headers,
    )
    assert notif_res.status_code == 200, notif_res.text
    notifs = notif_res.json()["data"]
    assert len(notifs) == 2
    assert {n["notification_type"] for n in notifs} == {"BIRTHDAY", "ANNIVERSARY"}
    assert all(n["category"] == "celebration" for n in notifs)
    for n in notifs:
        parsed_data = json.loads(n["data"])
        assert parsed_data["category"] == "celebration"

    # 5. Verify celebration_wish_logs endpoint lists both occasions
    logs_res = client.get(
        f"/api/v1/celebrations/wish-logs?wish_date={target.isoformat()}",
        headers=tokens["super"],
    )
    assert logs_res.status_code == 200, logs_res.text
    logs = [
        item
        for item in logs_res.json()["data"]
        if item["member_id"] == member["id"]
    ]
    assert {row["occasion"] for row in logs} == {"member_birthday", "anniversary"}
    assert all(
        row["push_sent"] and row["in_app_saved"] and row["whatsapp_sent"]
        for row in logs
    )


def test_cron_endpoint_secret_auth(client: TestClient, tokens: dict):
    # Without auth -> 401
    assert client.get("/api/v1/celebrations/cron").status_code == 401
    # Regular member -> 403
    assert (
        client.get("/api/v1/celebrations/cron", headers=tokens["member"]).status_code
        == 403
    )

    with patch("app.api.v1.celebrations.get_settings") as mock_cfg:
        mock_cfg.return_value.cron_secret = "super-secret-cron-token"
        # Wrong token -> 401
        bad = client.get(
            "/api/v1/celebrations/cron",
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert bad.status_code == 401

        # Valid cron secret with disabled auto-wish skips cleanly
        client.put(
            "/api/v1/celebrations/settings",
            headers=tokens["super"],
            json={"auto_wish_enabled": False},
        )
        good = client.get(
            "/api/v1/celebrations/cron?force=true",
            headers={"Authorization": "Bearer super-secret-cron-token"},
        )
        assert good.status_code == 200, good.text
        assert good.json()["data"]["skipped"] is True


def test_auto_wish_channel_toggles_and_spouse_birthday(
    client: TestClient, tokens: dict
):
    target = date(2026, 9, 12)
    member_phone = _next_phone()
    spouse_phone = _next_phone()
    member = _create_member(
        client,
        tokens["super"],
        full_name="Channel Toggle Member",
        mobile_number=member_phone,
        spouse_name="NA",
        spouse_dob="1994-09-12",
        spouse_mobile=spouse_phone,
    )

    # Toggle: WhatsApp ON, Push Notification OFF
    client.put(
        "/api/v1/celebrations/settings",
        headers=tokens["super"],
        json={
            "auto_wish_enabled": True,
            "send_via_whatsapp": True,
            "send_via_push_notification": False,
        },
    )

    with (
        patch(
            "app.integrations.firebase.send_fcm_push_async",
            new_callable=AsyncMock,
            return_value=True,
        ) as mock_fcm,
        patch(
            "app.services.celebration_auto_wish_service.send_celebration_whatsapp_wish",
            new_callable=AsyncMock,
            return_value=WhatsAppSendResult(success=True, message_id="wamid.sp"),
        ) as mock_wa,
    ):
        res = client.post(
            "/api/v1/celebrations/auto-wish/run",
            headers=tokens["super"],
            json={"date": target.isoformat()},
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert data["skipped"] is False
        assert data["push_sent_count"] == 0
        assert data["in_app_saved_count"] == 0
        assert data["whatsapp_sent_count"] >= 1
        assert mock_fcm.call_count == 0
        wa_phones = [c.kwargs["phone_number"] for c in mock_wa.call_args_list]
        assert spouse_phone in wa_phones
        wa_names = [c.kwargs["recipient_name"] for c in mock_wa.call_args_list]
        assert "NA" not in wa_names

    # Verify log recorded whatsapp_sent=True and push_sent=False
    logs_res = client.get(
        f"/api/v1/celebrations/wish-logs?wish_date={target.isoformat()}"
        "&occasion=spouse_birthday",
        headers=tokens["super"],
    )
    assert logs_res.status_code == 200, logs_res.text
    row = next(
        (r for r in logs_res.json()["data"] if r["member_id"] == member["id"]),
        None,
    )
    assert row is not None
    assert row["whatsapp_sent"] is True
    assert row["push_sent"] is False
    assert row["in_app_saved"] is False


@pytest.mark.asyncio
async def test_scheduler_tick_respects_time_and_runs_once():
    from app.core.redis import redis_client
    from app.database import async_session_factory, engine

    await engine.dispose()
    await redis_client.close()
    try:
        scheduler = CelebrationScheduler(async_session_factory)
        # Time 07:30 IST while auto_wish_time defaults to 08:00 -> no run
        with patch(
            "app.workers.celebration_scheduler.ist_now",
            return_value=datetime(2026, 8, 10, 7, 30, tzinfo=IST),
        ):
            res_early = await scheduler.tick()
            assert res_early is None

        # Time 08:05 IST -> runs once, then second tick at 08:06 skips in-process
        with patch(
            "app.workers.celebration_scheduler.ist_now",
            return_value=datetime(2026, 8, 10, 8, 5, tzinfo=IST),
        ):
            res_on_time = await scheduler.tick()
            assert res_on_time is not None
            assert res_on_time["wish_date"] == "2026-08-10"

        with patch(
            "app.workers.celebration_scheduler.ist_now",
            return_value=datetime(2026, 8, 10, 8, 6, tzinfo=IST),
        ):
            res_repeat = await scheduler.tick()
            assert res_repeat is None
    finally:
        await redis_client.close()
        await engine.dispose()
