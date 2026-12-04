"""Tests for the independent Federation Post Holders API."""

from __future__ import annotations

import json
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.core.security import hash_password
from app.main import app
from app.models.group import SocialGroup
from app.models.user import Role, User

PASSWORD = "StrongPass123!"

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n\x2d\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _psycopg_url() -> str:
    return get_settings().database_url.replace(
        "postgresql+asyncpg://", "postgresql+psycopg2://"
    )


def _next_phone() -> str:
    return f"+916{str(time.time_ns())[-9:]}"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_user(engine, role_name: str, phone: str, group_id=None) -> User:
    with Session(engine) as session:
        role = session.execute(
            select(Role).where(Role.name == role_name)
        ).scalar_one()
        user = User(
            phone_number=phone,
            password_hash=hash_password(PASSWORD),
            full_name=f"Fed {role_name}",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=role.id,
            group_id=group_id,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        return user


def _create_group(engine, name: str) -> SocialGroup:
    with Session(engine) as session:
        group = SocialGroup(name=name)
        session.add(group)
        session.commit()
        session.refresh(group)
        return group


def _login(client: TestClient, phone: str) -> str:
    response = client.post(
        "/api/v1/auth/login",
        json={"phone_number": phone, "password": PASSWORD},
    )
    assert response.status_code == 200, response.text
    return response.json()["tokens"]["access_token"]


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def engine():
    eng = create_engine(_psycopg_url(), poolclass=NullPool)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture(scope="module")
def world(client, engine):
    group = _create_group(engine, f"Fed Group {uuid.uuid4()}")

    super_phone = _next_phone()
    _create_user(engine, "SUPER_ADMIN", super_phone)

    group_admin_phone = _next_phone()
    _create_user(engine, "GROUP_ADMIN", group_admin_phone, group_id=group.id)

    member_phone = _next_phone()
    _create_user(engine, "MEMBER", member_phone, group_id=group.id)

    guest_phone = _next_phone()
    _create_user(engine, "GUEST", guest_phone)

    return {
        "super_token": _login(client, super_phone),
        "group_admin_token": _login(client, group_admin_phone),
        "member_token": _login(client, member_phone),
        "guest_token": _login(client, guest_phone),
    }


def test_create_list_search_update_and_delete_json(client, world):
    super_headers = _auth(world["super_token"])
    member_headers = _auth(world["member_token"])
    group_admin_headers = _auth(world["group_admin_token"])

    # Create a federation post holder with multiple members (designation optional)
    create_res = client.post(
        "/api/v1/federation-post-holders",
        headers=super_headers,
        json={
            "name": "National Executive Committee",
            "sort_order": 1,
            "members": [
                {
                    "member_name": "Dr. Rajesh Jain",
                    "designation": "National President",
                    "profile_photo_url": "https://cdn.example.com/rajesh.jpg",
                },
                {
                    "member_name": "Suresh Shah",
                    "designation": "   ",
                },
                {
                    "member_name": "Mahesh Kothari",
                },
            ],
        },
    )
    assert create_res.status_code == 200, create_res.text
    created_data = create_res.json()["data"]
    post_holder_id = created_data["id"]
    assert created_data["name"] == "National Executive Committee"
    assert created_data["member_count"] == 3
    assert [m["member_name"] for m in created_data["members"]] == [
        "Dr. Rajesh Jain",
        "Suresh Shah",
        "Mahesh Kothari",
    ]
    assert created_data["members"][0]["designation"] == "National President"
    assert (
        created_data["members"][0]["profile_photo_url"]
        == "https://cdn.example.com/rajesh.jpg"
    )
    assert created_data["members"][1]["designation"] is None
    assert created_data["members"][2]["designation"] is None
    assert created_data["members"][2]["profile_photo_url"] is None

    # Member and Group Admin can view from the second frontend
    for viewer_headers in (member_headers, group_admin_headers):
        list_res = client.get(
            "/api/v1/federation-post-holders",
            headers=viewer_headers,
            params={"search": "Kothari"},
        )
        assert list_res.status_code == 200, list_res.text
        items = list_res.json()["data"]
        assert any(item["id"] == post_holder_id for item in items)

        get_res = client.get(
            f"/api/v1/federation-post-holders/{post_holder_id}",
            headers=viewer_headers,
        )
        assert get_res.status_code == 200, get_res.text
        assert get_res.json()["data"]["member_count"] == 3

    # Update name without passing members -> existing members remain intact
    patch_res = client.patch(
        f"/api/v1/federation-post-holders/{post_holder_id}",
        headers=super_headers,
        json={"name": "Central Executive Board"},
    )
    assert patch_res.status_code == 200, patch_res.text
    assert patch_res.json()["data"]["name"] == "Central Executive Board"
    assert patch_res.json()["data"]["member_count"] == 3

    # Sync members via PATCH: keep 1, update 1, drop 1, add 1 new
    first_member_id = created_data["members"][0]["id"]
    second_member_id = created_data["members"][1]["id"]
    sync_res = client.patch(
        f"/api/v1/federation-post-holders/{post_holder_id}",
        headers=super_headers,
        json={
            "members": [
                {
                    "id": first_member_id,
                    "member_name": "Dr. Rajesh Jain",
                    "designation": "Chairman",
                    "profile_photo_url": "https://cdn.example.com/rajesh.jpg",
                },
                {
                    "id": second_member_id,
                    "member_name": "Suresh Shah",
                    "designation": "Secretary",
                },
                {
                    "member_name": "Anita Mehta",
                    "designation": "Treasurer",
                },
            ]
        },
    )
    assert sync_res.status_code == 200, sync_res.text
    synced = sync_res.json()["data"]
    assert synced["member_count"] == 3
    assert [m["member_name"] for m in synced["members"]] == [
        "Dr. Rajesh Jain",
        "Suresh Shah",
        "Anita Mehta",
    ]
    assert synced["members"][0]["designation"] == "Chairman"
    assert synced["members"][1]["designation"] == "Secretary"

    # Delete post holder
    del_res = client.delete(
        f"/api/v1/federation-post-holders/{post_holder_id}",
        headers=super_headers,
    )
    assert del_res.status_code == 200, del_res.text

    get_deleted = client.get(
        f"/api/v1/federation-post-holders/{post_holder_id}",
        headers=member_headers,
    )
    assert get_deleted.status_code == 404


def test_create_form_with_multiple_photos_and_member_endpoints(client, world):
    super_headers = _auth(world["super_token"])
    member_headers = _auth(world["member_token"])

    members_payload = [
        {
            "member_name": "First Photo Member",
            "designation": "Patron",
            "sort_order": 5,
            "photo_index": 0,
        },
        {
            "member_name": "No Photo Member",
            "sort_order": 1,
        },
        {
            "member_name": "Second Photo Member",
            "designation": "Trustee",
            "sort_order": 3,
            "photo_index": 1,
        },
    ]
    res = client.post(
        "/api/v1/federation-post-holders/form",
        headers=super_headers,
        data={
            "name": "Advisory Council",
            "sort_order": "2",
            "is_active": "true",
            "members_json": json.dumps(members_payload),
        },
        files=[
            ("photos", ("member1.png", PNG_BYTES, "image/png")),
            ("photos", ("member2.png", PNG_BYTES, "image/png")),
        ],
    )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    post_holder_id = data["id"]
    assert data["name"] == "Advisory Council"
    assert data["member_count"] == 3

    # Sorted by sort_order: 1, 3, 5
    by_name = {m["member_name"]: m for m in data["members"]}
    assert [m["member_name"] for m in data["members"]] == [
        "No Photo Member",
        "Second Photo Member",
        "First Photo Member",
    ]
    assert by_name["No Photo Member"]["profile_photo_url"] is None
    assert by_name["First Photo Member"]["profile_photo_url"] is not None
    assert by_name["Second Photo Member"]["profile_photo_url"] is not None

    # Verify uploaded photo URL is a valid HTTP/API URL and thumbnail is present
    photo_url = by_name["First Photo Member"]["profile_photo_url"]
    assert photo_url.startswith("http") or "/api/v1/media/" in photo_url
    assert by_name["First Photo Member"]["profile_photo_thumb_url"] is not None
    if "/api/v1/" in photo_url:
        media_path = photo_url.split("/api/v1/", 1)[1]
        img_res = client.get(f"/api/v1/{media_path}")
        assert img_res.status_code == 200
        assert img_res.headers["content-type"].startswith("image/")

    # Add a member via /members/form with photo
    add_res = client.post(
        f"/api/v1/federation-post-holders/{post_holder_id}/members/form",
        headers=super_headers,
        data={"member_name": "Added Form Member", "designation": "Advisor"},
        files={"photo": ("added.png", PNG_BYTES, "image/png")},
    )
    assert add_res.status_code == 200, add_res.text
    added_member = add_res.json()["data"]
    added_id = added_member["id"]
    assert added_member["member_name"] == "Added Form Member"
    assert added_member["profile_photo_url"] is not None

    # Update single member
    upd_res = client.patch(
        f"/api/v1/federation-post-holders/{post_holder_id}/members/{added_id}",
        headers=super_headers,
        json={"designation": "Chief Advisor"},
    )
    assert upd_res.status_code == 200, upd_res.text
    assert upd_res.json()["data"]["designation"] == "Chief Advisor"

    # Replace & delete member photo
    photo_rep = client.post(
        f"/api/v1/federation-post-holders/{post_holder_id}/members/{added_id}/photo",
        headers=super_headers,
        files={"file": ("new.png", PNG_BYTES, "image/png")},
    )
    assert photo_rep.status_code == 200, photo_rep.text
    assert photo_rep.json()["data"]["profile_photo_url"] is not None
    assert (
        photo_rep.json()["data"]["profile_photo_url"]
        != added_member["profile_photo_url"]
    )

    photo_del = client.delete(
        f"/api/v1/federation-post-holders/{post_holder_id}/members/{added_id}/photo",
        headers=super_headers,
    )
    assert photo_del.status_code == 200, photo_del.text
    assert photo_del.json()["data"]["profile_photo_url"] is None

    # Delete single member
    del_member = client.delete(
        f"/api/v1/federation-post-holders/{post_holder_id}/members/{added_id}",
        headers=super_headers,
    )
    assert del_member.status_code == 200, del_member.text

    # Verify list shows 3 remaining members
    check_res = client.get(
        f"/api/v1/federation-post-holders/{post_holder_id}",
        headers=member_headers,
    )
    assert check_res.status_code == 200
    assert check_res.json()["data"]["member_count"] == 3

    # Clean up uploaded R2 test objects via soft delete
    cleanup_res = client.delete(
        f"/api/v1/federation-post-holders/{post_holder_id}",
        headers=super_headers,
    )
    assert cleanup_res.status_code == 200


def test_permissions_and_isolation_from_trustees(client, world):
    super_headers = _auth(world["super_token"])
    group_admin_headers = _auth(world["group_admin_token"])
    member_headers = _auth(world["member_token"])
    guest_headers = _auth(world["guest_token"])

    # Unauthenticated and GUEST cannot read
    assert client.get("/api/v1/federation-post-holders").status_code == 401
    assert (
        client.get("/api/v1/federation-post-holders", headers=guest_headers).status_code
        == 403
    )

    # Create one item as super admin for permission checks
    created = client.post(
        "/api/v1/federation-post-holders",
        headers=super_headers,
        json={
            "name": "Isolated Committee",
            "members": [{"member_name": "Solo Member"}],
        },
    )
    assert created.status_code == 200
    post_holder_id = created.json()["data"]["id"]
    member_id = created.json()["data"]["members"][0]["id"]

    # GROUP_ADMIN and MEMBER cannot mutate
    for non_super in (group_admin_headers, member_headers):
        assert (
            client.post(
                "/api/v1/federation-post-holders",
                headers=non_super,
                json={"name": "Nope"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/federation-post-holders/form",
                headers=non_super,
                data={"name": "Nope"},
            ).status_code
            == 403
        )
        assert (
            client.patch(
                f"/api/v1/federation-post-holders/{post_holder_id}",
                headers=non_super,
                json={"name": "Nope"},
            ).status_code
            == 403
        )
        assert (
            client.delete(
                f"/api/v1/federation-post-holders/{post_holder_id}",
                headers=non_super,
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/federation-post-holders/{post_holder_id}/members",
                headers=non_super,
                json={"member_name": "Nope"},
            ).status_code
            == 403
        )
        assert (
            client.patch(
                f"/api/v1/federation-post-holders/{post_holder_id}/members/{member_id}",
                headers=non_super,
                json={"member_name": "Nope"},
            ).status_code
            == 403
        )
        assert (
            client.delete(
                f"/api/v1/federation-post-holders/{post_holder_id}/members/{member_id}",
                headers=non_super,
            ).status_code
            == 403
        )

    # Existing trustees/post-holders endpoint does NOT include Solo Member
    trustees_res = client.get(
        "/api/v1/trustees",
        headers=super_headers,
        params={"query": "Solo Member"},
    )
    assert trustees_res.status_code == 200
    assert trustees_res.json()["data"] == []
