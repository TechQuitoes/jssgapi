from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api.v1.members import _member_list_item, _member_out
from app.database import get_db
from app.dependencies import get_current_user
from app.main import app
from app.models.member import Member
from app.models.user import Role, User
from app.schemas.member import MemberCreate, MemberUpdate
from app.schemas.profile import ProfileOut, ProfileUpdate
from app.services.profile_service import PROFILE_FIELDS, ProfileService
from app.services.registration_sync_service import build_column_index, match_field


def _make_member(
    *, blood_group: str | None = None, profile_data: dict | None = None
) -> Member:
    now = datetime.now(UTC)
    member = Member(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        first_name="Asha",
        last_name="Jain",
        blood_group=blood_group,
        contact_phone="+919876543210",
        contact_email="asha@example.com",
        membership_status="APPROVED",
        is_profile_complete=True,
        is_post_holder=False,
        profile_data=profile_data if profile_data is not None else {},
        created_at=now,
        updated_at=now,
    )
    member.user = User(
        id=member.user_id,
        full_name="Asha Jain",
        phone_number="+919876543210",
        email="asha@example.com",
        password_hash="x",
        is_active=True,
        is_email_verified=True,
        is_phone_verified=True,
        role=Role(id=uuid.uuid4(), name="MEMBER"),
        created_at=now,
        updated_at=now,
    )
    member.group = None
    member.location = None
    member.family_members = []
    member.professional_info = []
    member.group_memberships = []
    return member


def test_blood_group_is_present_in_profile_schemas_and_fields():
    assert "blood_group" in PROFILE_FIELDS
    assert "spouse_blood_group" in PROFILE_FIELDS
    assert "blood_group" in ProfileUpdate.model_fields
    assert "spouse_blood_group" in ProfileUpdate.model_fields
    assert "blood_group" in ProfileOut.model_fields
    assert "spouse_blood_group" in ProfileOut.model_fields

    payload = ProfileUpdate(blood_group="O+", spouse_blood_group="B+")
    assert payload.blood_group == "O+"
    assert payload.spouse_blood_group == "B+"

    alias_payload = ProfileUpdate(wife_blood_group="AB-")
    assert alias_payload.spouse_blood_group == "AB-"


def test_profile_service_reads_and_falls_back_to_member_blood_group():
    service = ProfileService(MagicMock())

    # 1. Fallback to Member.blood_group when profile_data does not contain it
    m1 = _make_member(blood_group="B+", profile_data={"full_name": "Asha Jain"})
    assert service.get_profile_dict(m1)["blood_group"] == "B+"
    assert service.build_profile(m1).blood_group == "B+"

    # 2. Fallback to Member.blood_group when profile_data has None
    m2 = _make_member(blood_group="AB-", profile_data={"blood_group": None})
    assert service.get_profile_dict(m2)["blood_group"] == "AB-"
    assert service.build_profile(m2).blood_group == "AB-"

    # 3. profile_data value takes precedence when non-None
    m3 = _make_member(
        blood_group="A+",
        profile_data={"blood_group": "O-", "spouse_blood_group": "B+"},
    )
    assert service.get_profile_dict(m3)["blood_group"] == "O-"
    assert service.get_profile_dict(m3)["spouse_blood_group"] == "B+"
    assert service.build_profile(m3).blood_group == "O-"
    assert service.build_profile(m3).spouse_blood_group == "B+"


@pytest.mark.asyncio
async def test_profile_service_apply_values_syncs_and_clears_blood_group():
    session = AsyncMock()
    session.flush = AsyncMock()
    service = ProfileService(session)

    member = _make_member(blood_group=None, profile_data={})

    await service.apply_values(
        member, {"blood_group": "AB+", "spouse_blood_group": "O+"}
    )
    assert member.profile_data["blood_group"] == "AB+"
    assert member.profile_data["spouse_blood_group"] == "O+"
    assert member.blood_group == "AB+"

    # Explicit null clears both profile_data and column
    await service.apply_values(
        member, {"blood_group": None, "spouse_blood_group": None}
    )
    assert member.profile_data["blood_group"] is None
    assert member.profile_data["spouse_blood_group"] is None
    assert member.blood_group is None

    # Value exceeding VARCHAR(10) stays in profile_data without overflowing column
    await service.apply_values(member, {"blood_group": "O Positive Extra"})
    assert member.profile_data["blood_group"] == "O Positive Extra"
    assert member.blood_group is None


def test_member_schemas_and_serializers_include_blood_group():
    create_payload = MemberCreate(
        full_name="Asha Jain",
        phone_number="9876543210",
        blood_group="O+",
        spouse_blood_group="A+",
    )
    assert "blood_group" not in create_payload.member_columns()
    assert "spouse_blood_group" not in create_payload.member_columns()
    assert create_payload.profile_values()["blood_group"] == "O+"
    assert create_payload.profile_values()["spouse_blood_group"] == "A+"

    update_payload = MemberUpdate(blood_group="B-", wife_blood_group="AB+")
    assert "blood_group" not in update_payload.member_columns()
    assert "spouse_blood_group" not in update_payload.member_columns()
    assert update_payload.profile_values() == {
        "blood_group": "B-",
        "spouse_blood_group": "AB+",
    }

    service = ProfileService(MagicMock())
    member = _make_member(
        blood_group=None,
        profile_data={"blood_group": "O+", "spouse_blood_group": "B+"},
    )
    out = _member_out(member)
    assert out.blood_group == "O+"

    item = _member_list_item(member, service)
    assert item.blood_group == "O+"
    assert item.spouse_blood_group == "B+"
    assert item.model_dump(mode="json")["blood_group"] == "O+"
    assert item.model_dump(mode="json")["spouse_blood_group"] == "B+"


def test_profile_endpoints_return_and_update_blood_group():
    member = _make_member(blood_group="A+", profile_data={"full_name": "Asha Jain"})
    mock_db = AsyncMock()
    mock_db.flush = AsyncMock()

    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_current_user] = lambda: member.user

    try:
        with (
            patch("app.main.bootstrap_app", new_callable=AsyncMock),
            patch("app.main.redis_client.init", new_callable=AsyncMock),
            patch("app.main.redis_client.close", new_callable=AsyncMock),
            patch(
                "app.api.v1.profile.invalidate_member_cache", new_callable=AsyncMock
            ),
            patch.object(
                ProfileService,
                "_get_member",
                new_callable=AsyncMock,
                return_value=member,
            ),
            patch(
                "app.services.audit_service.AuditService.log", new_callable=AsyncMock
            ),
        ):
            with TestClient(app) as client:
                get_res = client.get("/api/v1/profile")
                assert get_res.status_code == 200, get_res.text
                body = get_res.json()
                assert body["success"] is True
                assert body["profile"]["blood_group"] == "A+"
                assert body["profile"]["spouse_blood_group"] is None
                assert body["data"]["blood_group"] == "A+"
                assert body["data"]["spouse_blood_group"] is None

                put_res = client.put(
                    "/api/v1/profile",
                    json={"blood_group": "O-", "spouse_blood_group": "AB+"},
                )
                assert put_res.status_code == 200, put_res.text
                assert member.blood_group == "O-"
                assert member.profile_data["blood_group"] == "O-"
                assert member.profile_data["spouse_blood_group"] == "AB+"

                get_after = client.get("/api/v1/profile")
                assert get_after.status_code == 200, get_after.text
                assert get_after.json()["profile"]["blood_group"] == "O-"
                assert get_after.json()["profile"]["spouse_blood_group"] == "AB+"
                assert get_after.json()["data"]["blood_group"] == "O-"
                assert get_after.json()["data"]["spouse_blood_group"] == "AB+"

                put_alias = client.put(
                    "/api/v1/profile", json={"wife_blood_group": "B+"}
                )
                assert put_alias.status_code == 200, put_alias.text
                assert member.profile_data["spouse_blood_group"] == "B+"
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


def test_registration_sheet_maps_blood_group_header():
    index = build_column_index()
    assert match_field(index, "Blood Group") == "blood_group"
    assert match_field(index, "Member Blood Group") == "blood_group"
    assert match_field(index, "Spouse Blood Group") == "spouse_blood_group"
    assert match_field(index, "Wife Blood Group") == "spouse_blood_group"
