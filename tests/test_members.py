from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.core.security import hash_password
from app.main import app
from app.models.family import FamilyMember
from app.models.member import Member
from app.models.member_group import MemberGroupMembership
from app.models.notification import Notification
from app.models.user import Role, User
from app.services.profile_service import PROFILE_FIELDS

PASSWORD = "StrongPass123!"

PROFILE_FIELD_SET = set(PROFILE_FIELDS)
EXISTING_MEMBER_FIELDS = {
    "id",
    "user_id",
    "group_id",
    "first_name",
    "last_name",
    "membership_status",
    "user",
    "family_members",
    "professional_info",
    "created_at",
    "updated_at",
}


def _psycopg_url() -> str:
    return get_settings().database_url.replace(
        "postgresql+asyncpg://", "postgresql+psycopg2://"
    )


def _next_phone() -> str:
    return f"+916{str(time.time_ns())[-9:]}"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def _mock_firebase():
    from unittest import mock

    def _fake_verify_id_token(id_token: str) -> dict:
        return {"uid": f"members-{id_token}", "phone_number": id_token}

    with mock.patch(
        "app.services.auth_service.firebase_verify_id_token", _fake_verify_id_token
    ):
        yield


@pytest.fixture(scope="module")
def super_admin(client: TestClient, _mock_firebase) -> str:
    """A SUPER_ADMIN token.

    ``GET /members`` used to accept anonymous requests; it is now authenticated
    and group scoped, so these shape tests have to call it as an admin.
    """
    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    phone = _next_phone()
    try:
        with Session(engine) as session:
            role = session.execute(
                select(Role).where(Role.name == "SUPER_ADMIN")
            ).scalar_one()
            user = User(
                phone_number=phone,
                password_hash=hash_password(PASSWORD),
                full_name="Members Shape Admin",
                is_email_verified=True,
                is_phone_verified=True,
                role_id=role.id,
            )
            session.add(user)
            session.commit()

        # Log in through the real endpoint rather than minting a token, so this
        # fixture also proves the login response stays usable for the panel.
        response = client.post(
            "/api/v1/auth/login",
            json={"phone_number": phone, "password": PASSWORD},
        )
        assert response.status_code == 200, response.text
        yield response.json()["tokens"]["access_token"]
    finally:
        with Session(engine) as session:
            session.execute(delete(User).where(User.phone_number == phone))
            session.commit()
        engine.dispose()


@pytest.fixture(scope="module")
def auth(super_admin: str) -> dict:
    return {"Authorization": f"Bearer {super_admin}"}


@pytest.fixture(scope="module", autouse=True)
def _seed_member(client: TestClient, auth: dict) -> None:
    """One member so the shape and pagination assertions have a row to read.

    Without it these tests pass vacuously - or fail - on a fresh test database.
    """
    response = client.post(
        "/api/v1/members",
        json={"full_name": "Seed Member", "mobile_number": _next_phone()},
        headers=auth,
    )
    assert response.status_code in (200, 201), response.text


def _assert_items(items: list[dict]) -> None:
    for item in items:
        missing = PROFILE_FIELD_SET - item.keys()
        assert not missing, f"missing profile fields: {sorted(missing)}"
        assert EXISTING_MEMBER_FIELDS <= item.keys()
        for field in PROFILE_FIELD_SET:
            value = item[field]
            assert value is None or isinstance(
                value, str
            ), f"{field} is neither null nor a string: {value!r}"


def test_members_list_returns_every_profile_field(client: TestClient, auth: dict):
    response = client.get("/api/v1/members", params={"page_size": 100}, headers=auth)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["message"] == "Members fetched successfully"
    assert body["pagination"]["page"] == 1

    items = body["data"]
    assert len(items) == min(body["pagination"]["total"], 100)
    _assert_items(items)


def test_members_list_search_returns_every_profile_field(
    client: TestClient, auth: dict
):
    listing = client.get("/api/v1/members", params={"page_size": 100}, headers=auth)
    assert listing.status_code == 200, listing.text
    sample = listing.json()["data"]
    if not sample:
        pytest.skip("no members in the database to search for")

    response = client.get(
        "/api/v1/members", params={"query": sample[0]["first_name"]}, headers=auth
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert "pagination" in body
    assert body["pagination"]["total"] >= len(body["data"])
    assert body["pagination"]["total_pages"] >= 1
    _assert_items(body["data"])


def test_members_list_keeps_pagination_envelope(client: TestClient, auth: dict):
    response = client.get(
        "/api/v1/members", params={"page": 1, "page_size": 2}, headers=auth
    )
    assert response.status_code == 200, response.text
    pagination = response.json()["pagination"]
    assert pagination["page"] == 1
    assert pagination["page_size"] == 2
    assert pagination["total_pages"] >= 1


def _create_member_in_group(client: TestClient, auth: dict, group_name: str) -> str:
    response = client.post(
        "/api/v1/members",
        json={
            "full_name": f"Group Filter {str(time.time_ns())[-6:]}",
            "mobile_number": _next_phone(),
            "social_group_name": group_name,
        },
        headers=auth,
    )
    assert response.status_code in (200, 201), response.text
    return response.json()["data"]["id"]


def _ids(body: dict) -> list[str]:
    return [item["id"] for item in body["data"]]


def test_members_list_filters_by_social_group_name(client: TestClient, auth: dict):
    group_name = f"Filter Group {str(time.time_ns())[-6:]}"
    member_id = _create_member_in_group(client, auth, group_name)

    filtered = client.get(
        "/api/v1/members",
        params={"group_name": group_name, "page_size": 100},
        headers=auth,
    )
    assert filtered.status_code == 200, filtered.text
    assert member_id in _ids(filtered.json())

    # Case and padding differences must not change the result set.
    loose = client.get(
        "/api/v1/members",
        params={"group_name": f"  {group_name.upper()}  ", "page_size": 100},
        headers=auth,
    )
    assert loose.status_code == 200, loose.text
    assert member_id in _ids(loose.json())

    missing = client.get(
        "/api/v1/members",
        params={"group_name": f"Nobody {str(time.time_ns())[-6:]}", "page_size": 100},
        headers=auth,
    )
    assert missing.status_code == 200, missing.text
    assert member_id not in _ids(missing.json())

    # A blank filter is "no filter", not a group literally named "".
    blank = client.get(
        "/api/v1/members", params={"group_name": "   ", "page_size": 100}, headers=auth
    )
    assert blank.status_code == 200, blank.text
    assert blank.json()["pagination"]["total"] >= 1


def test_members_list_search_applies_the_group_name_filter(
    client: TestClient, auth: dict
):
    group_name = f"Search Group {str(time.time_ns())[-6:]}"
    member_id = _create_member_in_group(client, auth, group_name)

    response = client.get(
        "/api/v1/members",
        params={"query": "Group", "group_name": group_name, "page_size": 100},
        headers=auth,
    )
    assert response.status_code == 200, response.text
    # The group filter must narrow the search too: every member sharing the
    # first name but sitting in another group stays out of the result.
    assert _ids(response.json()) == [member_id]


def test_members_social_groups_lists_distinct_names(client: TestClient, auth: dict):
    group_name = f"Distinct Group {str(time.time_ns())[-6:]}"
    _create_member_in_group(client, auth, group_name)

    response = client.get("/api/v1/members/social-groups", headers=auth)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    names = body["data"]
    assert all(isinstance(name, str) for name in names)
    assert group_name in names
    assert len(names) == len(set(names))
    assert names == sorted(names, key=str.casefold)


def test_members_social_groups_collapses_case_variants(client: TestClient, auth: dict):
    """Free-text names that differ only by case/padding are one group.

    The panel's group directory lists these names directly, so returning
    "Jssg professional unity" and "JSSG PROFESSIONAL UNITY" separately is what
    made a single group appear several times.
    """
    stem = f"Unity Case {str(time.time_ns())[-6:]}"
    _create_member_in_group(client, auth, stem.upper())
    _create_member_in_group(client, auth, f"  {stem.lower()}  ")

    response = client.get("/api/v1/members/social-groups", headers=auth)
    assert response.status_code == 200, response.text
    names = response.json()["data"]
    matches = [name for name in names if name.casefold() == stem.casefold()]
    assert len(matches) == 1, matches


def test_members_list_includes_group_name(client: TestClient, auth: dict):
    """``group_name`` must accompany ``group_id`` in the member payload.

    The panel shows the group a member belongs to; without the name it would
    have to resolve every ``group_id`` with a second request.
    """
    group_name = f"Linked Group {str(time.time_ns())[-6:]}"
    group = client.post(
        "/api/v1/groups",
        json={"name": group_name, "state": "Madhya Pradesh", "city": "Indore"},
        headers=auth,
    )
    assert group.status_code in (200, 201), group.text
    group_id = group.json()["data"]["id"]

    created = client.post(
        "/api/v1/members",
        json={
            "full_name": "Group Name Member",
            "mobile_number": _next_phone(),
            "group_id": group_id,
        },
        headers=auth,
    )
    assert created.status_code in (200, 201), created.text
    member = created.json()["data"]
    assert member["group_id"] == group_id
    assert member["group_name"] == group_name

    listing = client.get(
        "/api/v1/members",
        params={"group_id": group_id, "page_size": 100},
        headers=auth,
    )
    assert listing.status_code == 200, listing.text
    item = next(i for i in listing.json()["data"] if i["id"] == member["id"])
    assert item["group_name"] == group_name


def test_super_admin_sees_pending_registration_immediately_and_notification(
    client: TestClient, auth: dict
) -> None:
    """Registering with a group invalidates member cache and notifies Super Admin."""
    group = client.post(
        "/api/v1/groups",
        json={
            "name": f"Pending Reg Group {time.time_ns()}",
            "city": "Indore",
            "state": "Madhya Pradesh",
        },
        headers=auth,
    )
    assert group.status_code in (200, 201), group.text
    group_id = group.json()["data"]["id"]

    # Warm the Super Admin PENDING cache before registration.
    warm_resp = client.get(
        "/api/v1/members",
        params={"status": "PENDING", "page": 1, "page_size": 100},
        headers=auth,
    )
    assert warm_resp.status_code == 200, warm_resp.text

    reg_phone = _next_phone()
    reg_resp = client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Pending Reg User",
            "phone_number": reg_phone.removeprefix("+91"),
            "password": PASSWORD,
            "confirm_password": PASSWORD,
            "group_id": group_id,
        },
    )
    assert reg_resp.status_code == 200, reg_resp.text

    # Immediately visible to Super Admin without group_id restriction.
    pending_resp = client.get(
        "/api/v1/members",
        params={"status": "PENDING", "page": 1, "page_size": 100},
        headers=auth,
    )
    assert pending_resp.status_code == 200, pending_resp.text
    pending_items = pending_resp.json()["data"]
    pending_member = next(
        (m for m in pending_items if m.get("contact_phone") == reg_phone or m.get("phone") == reg_phone),
        None,
    )
    assert pending_member is not None, "Newly registered pending member not visible to Super Admin"
    assert pending_member["membership_status"] == "PENDING"
    member_id = pending_member["id"]

    # Super Admin receives an in-app notification in /api/v1/notifications.
    notif_resp = client.get("/api/v1/notifications", headers=auth)
    assert notif_resp.status_code == 200, notif_resp.text
    notif_items = notif_resp.json()["data"]
    assert any(
        n.get("notification_type") == "MEMBER_REGISTRATION" and n.get("entity_id") == member_id
        for n in notif_items
    ), "Super Admin did not receive MEMBER_REGISTRATION notification"

    # Approving invalidates both PENDING and APPROVED caches.
    approve_resp = client.post(
        f"/api/v1/members/{member_id}/approve",
        json={"status": "APPROVED"},
        headers=auth,
    )
    assert approve_resp.status_code == 200, approve_resp.text

    after_pending = client.get(
        "/api/v1/members",
        params={"status": "PENDING", "page": 1, "page_size": 100},
        headers=auth,
    )
    assert after_pending.status_code == 200
    assert all(m["id"] != member_id for m in after_pending.json()["data"])

    after_approved = client.get(
        "/api/v1/members",
        params={"status": "APPROVED", "page": 1, "page_size": 100},
        headers=auth,
    )
    assert after_approved.status_code == 200
    assert any(m["id"] == member_id for m in after_approved.json()["data"])


def test_rejecting_member_hard_deletes_all_records(
    client: TestClient, auth: dict
) -> None:
    """Rejecting a member removes Member, User, family, membership, and notifications."""
    group = client.post(
        "/api/v1/groups",
        json={
            "name": f"Reject Delete Group {time.time_ns()}",
            "city": "Indore",
            "state": "Madhya Pradesh",
        },
        headers=auth,
    )
    assert group.status_code in (200, 201), group.text
    group_id = group.json()["data"]["id"]

    reg_phone = _next_phone()
    spouse_phone = _next_phone()
    reg_resp = client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Reject Delete User",
            "phone_number": reg_phone.removeprefix("+91"),
            "spouse_mobile": spouse_phone.removeprefix("+91"),
            "password": PASSWORD,
            "confirm_password": PASSWORD,
            "group_id": group_id,
        },
    )
    assert reg_resp.status_code == 200, reg_resp.text
    user_id = reg_resp.json()["user"]["id"]

    before_dir = client.get(
        "/api/v1/members",
        params={"group_id": group_id, "page": 1, "page_size": 100},
        headers=auth,
    )
    assert before_dir.status_code == 200
    total_before = before_dir.json()["pagination"]["total"]
    target = next(
        (m for m in before_dir.json()["data"] if m.get("contact_phone") == reg_phone or m.get("phone") == reg_phone),
        None,
    )
    assert target is not None
    member_id = target["id"]

    reject_resp = client.post(
        f"/api/v1/members/{member_id}/approve",
        json={"status": "REJECTED", "rejection_reason": "Duplicate entry"},
        headers=auth,
    )
    assert reject_resp.status_code == 200, reject_resp.text
    assert reject_resp.json()["data"]["membership_status"] == "REJECTED"

    # Directory listing and count must no longer include the rejected member.
    after_dir = client.get(
        "/api/v1/members",
        params={"group_id": group_id, "page": 1, "page_size": 100},
        headers=auth,
    )
    assert after_dir.status_code == 200
    assert after_dir.json()["pagination"]["total"] == total_before - 1
    assert all(m["id"] != member_id for m in after_dir.json()["data"])

    # GET /members/{member_id} must return 404.
    get_resp = client.get(f"/api/v1/members/{member_id}", headers=auth)
    assert get_resp.status_code == 404

    # Database must have zero leftover rows for this member/user.
    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    with engine.connect() as conn:
        assert conn.execute(select(Member.id).where(Member.id == member_id)).scalar_one_or_none() is None
        assert conn.execute(select(User.id).where(User.id == user_id)).scalar_one_or_none() is None
        assert conn.execute(select(FamilyMember.id).where(FamilyMember.member_id == member_id)).scalar_one_or_none() is None
        assert conn.execute(select(MemberGroupMembership.id).where(MemberGroupMembership.member_id == member_id)).scalar_one_or_none() is None
        assert conn.execute(
            select(Notification.id).where(Notification.entity_type == "member", Notification.entity_id == member_id)
        ).scalar_one_or_none() is None
    engine.dispose()


def test_rejecting_guest_hard_deletes_user(client: TestClient, auth: dict) -> None:
    """Rejecting a guest deletes the User record completely."""
    guest_phone = _next_phone()
    reg_resp = client.post(
        "/api/v1/auth/register-guest",
        json={
            "full_name": "Reject Guest User",
            "phone_number": guest_phone.removeprefix("+91"),
            "password": PASSWORD,
            "confirm_password": PASSWORD,
        },
    )
    assert reg_resp.status_code == 200, reg_resp.text
    guest_id = reg_resp.json()["user"]["id"]

    reject_resp = client.post(
        f"/api/v1/guests/{guest_id}/approve",
        json={"status": "REJECTED", "rejection_reason": "Not eligible"},
        headers=auth,
    )
    assert reject_resp.status_code == 200, reject_resp.text
    assert reject_resp.json()["data"]["status"] == "REJECTED"

    list_resp = client.get("/api/v1/guests", headers=auth)
    assert list_resp.status_code == 200
    assert all(g["id"] != guest_id for g in list_resp.json()["data"])

    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    with engine.connect() as conn:
        assert conn.execute(select(User.id).where(User.id == guest_id)).scalar_one_or_none() is None
    engine.dispose()


def test_deleting_member_hard_deletes_all_records_and_allows_reregistration(
    client: TestClient, auth: dict
) -> None:
    """Deleting a member removes Member, User, family, membership, and frees phone/email."""
    group = client.post(
        "/api/v1/groups",
        json={
            "name": f"Hard Delete Group {time.time_ns()}",
            "city": "Indore",
            "state": "Madhya Pradesh",
        },
        headers=auth,
    )
    assert group.status_code in (200, 201), group.text
    group_id = group.json()["data"]["id"]

    reg_phone = _next_phone()
    spouse_phone = _next_phone()
    email = f"harddelete_{time.time_ns()}@example.com"
    reg_payload = {
        "full_name": "Hard Delete User",
        "email": email,
        "phone_number": reg_phone.removeprefix("+91"),
        "spouse_mobile": spouse_phone.removeprefix("+91"),
        "password": PASSWORD,
        "confirm_password": PASSWORD,
        "group_id": group_id,
    }
    reg_resp = client.post("/api/v1/auth/register", json=reg_payload)
    assert reg_resp.status_code == 200, reg_resp.text
    user_id = reg_resp.json()["user"]["id"]

    listing = client.get(
        "/api/v1/members",
        params={"group_id": group_id, "page": 1, "page_size": 100},
        headers=auth,
    )
    assert listing.status_code == 200
    target = next(
        (m for m in listing.json()["data"] if m.get("contact_phone") == reg_phone or m.get("phone") == reg_phone),
        None,
    )
    assert target is not None
    member_id = target["id"]

    del_resp = client.delete(f"/api/v1/members/{member_id}", headers=auth)
    assert del_resp.status_code == 200, del_resp.text

    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    with engine.connect() as conn:
        assert conn.execute(select(Member.id).where(Member.id == member_id)).scalar_one_or_none() is None
        assert conn.execute(select(User.id).where(User.id == user_id)).scalar_one_or_none() is None
        assert conn.execute(select(FamilyMember.id).where(FamilyMember.member_id == member_id)).scalar_one_or_none() is None
        assert conn.execute(select(MemberGroupMembership.id).where(MemberGroupMembership.member_id == member_id)).scalar_one_or_none() is None
        assert conn.execute(
            select(Notification.id).where(Notification.entity_type == "member", Notification.entity_id == member_id)
        ).scalar_one_or_none() is None
    engine.dispose()

    # Re-registering with the exact same phone, spouse mobile, and email must succeed.
    rereg_resp = client.post("/api/v1/auth/register", json=reg_payload)
    assert rereg_resp.status_code == 200, rereg_resp.text


def test_deleting_guest_hard_deletes_user_and_allows_reregistration(
    client: TestClient, auth: dict
) -> None:
    """Deleting a guest removes the User record so the same phone can re-register."""
    guest_phone = _next_phone()
    payload = {
        "full_name": "Delete Guest User",
        "phone_number": guest_phone.removeprefix("+91"),
        "password": PASSWORD,
        "confirm_password": PASSWORD,
    }
    reg_resp = client.post("/api/v1/auth/register-guest", json=payload)
    assert reg_resp.status_code == 200, reg_resp.text
    guest_id = reg_resp.json()["user"]["id"]

    del_resp = client.delete(f"/api/v1/guests/{guest_id}", headers=auth)
    assert del_resp.status_code == 200, del_resp.text

    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    with engine.connect() as conn:
        assert conn.execute(select(User.id).where(User.id == guest_id)).scalar_one_or_none() is None
    engine.dispose()

    rereg_resp = client.post("/api/v1/auth/register-guest", json=payload)
    assert rereg_resp.status_code == 200, rereg_resp.text
