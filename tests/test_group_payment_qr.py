"""Authorization and persistence tests for group payment QR upload/delete."""

from __future__ import annotations

import time
import uuid
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.core.constants import MemberStatus
from app.core.security import hash_password
from app.main import app
from app.models.group import SocialGroup
from app.models.media import Media
from app.models.member import Member
from app.models.user import Role, User
from app.services.media_storage import DatabaseStorage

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


def _create_user(
    engine, role_name: str, phone: str, group_id=None
) -> User:
    with Session(engine) as session:
        role = session.execute(
            select(Role).where(Role.name == role_name)
        ).scalar_one()
        user = User(
            phone_number=phone,
            password_hash=hash_password(PASSWORD),
            full_name=f"QR Test {role_name}",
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


def _create_member(engine, user_id, group_id) -> Member:
    with Session(engine) as session:
        member = Member(
            user_id=user_id,
            group_id=group_id,
            first_name="QR",
            last_name="Member",
            membership_status=MemberStatus.APPROVED.value,
        )
        session.add(member)
        session.commit()
        session.refresh(member)
        return member


def _login(client: TestClient, phone: str) -> str:
    resp = client.post(
        "/api/v1/auth/login",
        json={"phone_number": phone, "password": PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["tokens"]["access_token"]


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _use_db_storage(monkeypatch):
    storage = DatabaseStorage()
    monkeypatch.setattr("app.services.media_service.get_storage", lambda: storage)
    monkeypatch.setattr("app.services.media_storage.get_storage", lambda: storage)


@pytest.fixture(scope="module")
def qr_world(client: TestClient):
    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    group_a = _create_group(engine, f"QR Group A {uuid.uuid4().hex[:8]}")
    group_b = _create_group(engine, f"QR Group B {uuid.uuid4().hex[:8]}")

    super_admin = _create_user(engine, "SUPER_ADMIN", _next_phone())
    group_admin_a = _create_user(engine, "GROUP_ADMIN", _next_phone(), group_a.id)
    unassigned_group_admin = _create_user(engine, "GROUP_ADMIN", _next_phone(), None)
    member_user_a = _create_user(engine, "MEMBER", _next_phone())
    _create_member(engine, group_admin_a.id, group_a.id)
    _create_member(engine, member_user_a.id, group_a.id)

    user_ids = [
        super_admin.id,
        group_admin_a.id,
        unassigned_group_admin.id,
        member_user_a.id,
    ]
    group_ids = [group_a.id, group_b.id]

    data = {
        "engine": engine,
        "group_a_id": group_a.id,
        "group_b_id": group_b.id,
        "tokens": {
            "SUPER_ADMIN": _login(client, super_admin.phone_number),
            "GROUP_ADMIN_A": _login(client, group_admin_a.phone_number),
            "UNASSIGNED_GROUP_ADMIN": _login(client, unassigned_group_admin.phone_number),
            "MEMBER_A": _login(client, member_user_a.phone_number),
        },
    }

    yield data

    with Session(engine) as session:
        session.execute(delete(Media).where(Media.owner_id.in_(group_ids)))
        session.execute(delete(Member).where(Member.user_id.in_(user_ids)))
        session.execute(
            update(User).where(User.id.in_(user_ids)).values(group_id=None)
        )
        session.execute(delete(User).where(User.id.in_(user_ids)))
        session.execute(delete(SocialGroup).where(SocialGroup.id.in_(group_ids)))
        session.commit()
    engine.dispose()


def test_group_admin_can_upload_replace_and_delete_own_payment_qr(
    client: TestClient, qr_world
):
    group_a_id = qr_world["group_a_id"]
    admin_headers = _auth(qr_world["tokens"]["GROUP_ADMIN_A"])
    member_headers = _auth(qr_world["tokens"]["MEMBER_A"])

    # Prime group list cache before upload to verify cache invalidation.
    pre_list = client.get("/api/v1/groups?page_size=100", headers=member_headers)
    assert pre_list.status_code == 200, pre_list.text

    # 1. Group Admin uploads QR for their own group.
    upload_resp = client.post(
        f"/api/v1/groups/{group_a_id}/payment-qr",
        files={"file": ("qr.png", PNG_BYTES, "image/png")},
        headers=admin_headers,
    )
    assert upload_resp.status_code == 200, upload_resp.text
    first_url = upload_resp.json()["data"]["payment_qr_url"]
    assert first_url

    # Uploaded QR URL is publicly readable via media content endpoint.
    qr_fetch = client.get(urlsplit(first_url).path)
    assert qr_fetch.status_code == 200, qr_fetch.text

    # 2. Group Admin (e.g. from another device) and group member both see payment_qr_url.
    for viewer_headers in (admin_headers, member_headers):
        get_resp = client.get(
            f"/api/v1/groups/{group_a_id}",
            headers=viewer_headers,
        )
        assert get_resp.status_code == 200, get_resp.text
        assert get_resp.json()["data"]["payment_qr_url"] == first_url

    post_list = client.get("/api/v1/groups?page_size=100", headers=member_headers)
    assert post_list.status_code == 200, post_list.text
    listed_group = next(
        (g for g in post_list.json()["data"] if g["id"] == str(group_a_id)), None
    )
    assert listed_group is not None
    assert listed_group["payment_qr_url"] == first_url

    # 3. Persisted in PostgreSQL.
    with Session(qr_world["engine"]) as session:
        row = session.get(SocialGroup, group_a_id)
        assert row is not None
        assert row.payment_qr_url == first_url
        assert row.payment_qr_object_key

    # 4. Group Admin replaces existing QR with a new one.
    replace_resp = client.post(
        f"/api/v1/groups/{group_a_id}/payment-qr",
        files={"file": ("qr2.png", PNG_BYTES, "image/png")},
        headers=admin_headers,
    )
    assert replace_resp.status_code == 200, replace_resp.text
    second_url = replace_resp.json()["data"]["payment_qr_url"]
    assert second_url
    assert second_url != first_url

    member_get = client.get(f"/api/v1/groups/{group_a_id}", headers=member_headers)
    assert member_get.status_code == 200, member_get.text
    assert member_get.json()["data"]["payment_qr_url"] == second_url

    # 5. Group Admin deletes their own group's QR.
    del_resp = client.delete(
        f"/api/v1/groups/{group_a_id}/payment-qr",
        headers=admin_headers,
    )
    assert del_resp.status_code == 200, del_resp.text
    assert del_resp.json()["data"]["payment_qr_url"] is None

    after_del = client.get(f"/api/v1/groups/{group_a_id}", headers=member_headers)
    assert after_del.status_code == 200, after_del.text
    assert after_del.json()["data"]["payment_qr_url"] is None


def test_group_admin_cannot_manage_other_group_payment_qr_or_edit_group_settings(
    client: TestClient, qr_world
):
    group_a_id = qr_world["group_a_id"]
    group_b_id = qr_world["group_b_id"]
    admin_a_headers = _auth(qr_world["tokens"]["GROUP_ADMIN_A"])
    unassigned_headers = _auth(qr_world["tokens"]["UNASSIGNED_GROUP_ADMIN"])

    # Another group's QR cannot be uploaded or deleted.
    assert (
        client.post(
            f"/api/v1/groups/{group_b_id}/payment-qr",
            files={"file": ("qr.png", PNG_BYTES, "image/png")},
            headers=admin_a_headers,
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/v1/groups/{group_b_id}/payment-qr",
            headers=admin_a_headers,
        ).status_code
        == 403
    )

    # Unassigned Group Admin cannot upload or delete.
    assert (
        client.post(
            f"/api/v1/groups/{group_a_id}/payment-qr",
            files={"file": ("qr.png", PNG_BYTES, "image/png")},
            headers=unassigned_headers,
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/v1/groups/{group_a_id}/payment-qr",
            headers=unassigned_headers,
        ).status_code
        == 403
    )

    # General group-settings edits (PATCH /groups/{id}) remain Super-Admin-only.
    assert (
        client.patch(
            f"/api/v1/groups/{group_a_id}",
            json={"name": "Renamed By Group Admin"},
            headers=admin_a_headers,
        ).status_code
        == 403
    )


def test_member_cannot_upload_or_delete_payment_qr(client: TestClient, qr_world):
    group_a_id = qr_world["group_a_id"]
    member_headers = _auth(qr_world["tokens"]["MEMBER_A"])

    assert (
        client.post(
            f"/api/v1/groups/{group_a_id}/payment-qr",
            files={"file": ("qr.png", PNG_BYTES, "image/png")},
            headers=member_headers,
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/v1/groups/{group_a_id}/payment-qr",
            headers=member_headers,
        ).status_code
        == 403
    )


def test_super_admin_can_upload_and_delete_any_group_payment_qr(
    client: TestClient, qr_world
):
    group_b_id = qr_world["group_b_id"]
    super_headers = _auth(qr_world["tokens"]["SUPER_ADMIN"])

    up = client.post(
        f"/api/v1/groups/{group_b_id}/payment-qr",
        files={"file": ("qr.png", PNG_BYTES, "image/png")},
        headers=super_headers,
    )
    assert up.status_code == 200, up.text
    url = up.json()["data"]["payment_qr_url"]
    assert url

    fetched = client.get(f"/api/v1/groups/{group_b_id}", headers=super_headers)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["data"]["payment_qr_url"] == url

    deleted = client.delete(
        f"/api/v1/groups/{group_b_id}/payment-qr",
        headers=super_headers,
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["payment_qr_url"] is None
