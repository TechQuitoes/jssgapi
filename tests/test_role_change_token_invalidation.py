from __future__ import annotations

import time
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.core.security import hash_password
from app.main import app
from app.models.group import SocialGroup
from app.models.member import Member
from app.models.user import Role, User

PASSWORD = "StrongPass123!"


def _psycopg_url() -> str:
    url = get_settings().database_url.replace(
        "postgresql+asyncpg://", "postgresql+psycopg2://"
    )
    return url


def _next_phone() -> str:
    return f"+917{str(time.time_ns())[-9:]}"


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
            full_name=f"Role Test {role_name}",
            is_active=True,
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
        group = SocialGroup(
            name=name,
            state="Madhya Pradesh",
            city="Indore",
            status="ACTIVE",
            is_active=True,
        )
        session.add(group)
        session.commit()
        session.refresh(group)
        return group


def _login(client: TestClient, phone: str) -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login",
        json={"phone_number": phone, "password": PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["tokens"]


def _cleanup_records(
    engine, user_ids: list[uuid.UUID], group_ids: list[uuid.UUID]
) -> None:
    with Session(engine) as session:
        if user_ids:
            session.execute(delete(Member).where(Member.user_id.in_(user_ids)))
            session.execute(
                update(User).where(User.id.in_(user_ids)).values(group_id=None)
            )
            session.execute(delete(User).where(User.id.in_(user_ids)))
        if group_ids:
            session.execute(delete(SocialGroup).where(SocialGroup.id.in_(group_ids)))
        session.commit()


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def db_engine():
    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    yield engine
    engine.dispose()


def test_patch_user_role_revokes_access_and_refresh_tokens(client, db_engine):
    admin = _create_user(db_engine, "SUPER_ADMIN", _next_phone())
    target = _create_user(db_engine, "MEMBER", _next_phone())
    group = _create_group(db_engine, f"Role Invalidation Group {uuid.uuid4().hex[:8]}")

    try:
        admin_tokens = _login(client, admin.phone_number)
        admin_headers = _auth(admin_tokens["access_token"])

        member_tokens = _login(client, target.phone_number)
        me_resp = client.get(
            "/api/v1/auth/me", headers=_auth(member_tokens["access_token"])
        )
        assert me_resp.status_code == 200, me_resp.text
        assert me_resp.json()["role"]["name"] == "MEMBER"

        # Promote MEMBER -> GROUP_ADMIN
        promote = client.patch(
            f"/api/v1/users/{target.id}/role",
            json={"role_name": "GROUP_ADMIN", "group_id": str(group.id)},
            headers=admin_headers,
        )
        assert promote.status_code == 200, promote.text

        # Existing access token & refresh token must fail immediately with 401
        assert (
            client.get(
                "/api/v1/auth/me", headers=_auth(member_tokens["access_token"])
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": member_tokens["refresh_token"]},
            ).status_code
            == 401
        )

        # Re-login succeeds and reflects the new role
        new_tokens = _login(client, target.phone_number)
        me_after = client.get(
            "/api/v1/auth/me", headers=_auth(new_tokens["access_token"])
        )
        assert me_after.status_code == 200, me_after.text
        assert me_after.json()["role"]["name"] == "GROUP_ADMIN"

        refresh_after = client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": new_tokens["refresh_token"]},
        )
        assert refresh_after.status_code == 200, refresh_after.text
        assert refresh_after.json()["user"]["role"]["name"] == "GROUP_ADMIN"
        rotated_tokens = refresh_after.json()["tokens"]

        # Demote GROUP_ADMIN -> MEMBER
        demote = client.patch(
            f"/api/v1/users/{target.id}/role",
            json={"role_name": "MEMBER"},
            headers=admin_headers,
        )
        assert demote.status_code == 200, demote.text

        # Latest access & refresh tokens must fail immediately with 401
        assert (
            client.get(
                "/api/v1/auth/me", headers=_auth(rotated_tokens["access_token"])
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": rotated_tokens["refresh_token"]},
            ).status_code
            == 401
        )

        # Re-login succeeds with MEMBER role
        final_tokens = _login(client, target.phone_number)
        me_final = client.get(
            "/api/v1/auth/me", headers=_auth(final_tokens["access_token"])
        )
        assert me_final.status_code == 200, me_final.text
        assert me_final.json()["role"]["name"] == "MEMBER"
    finally:
        _cleanup_records(db_engine, [admin.id, target.id], [group.id])


def test_assign_and_remove_group_admin_revokes_tokens(client, db_engine):
    admin = _create_user(db_engine, "SUPER_ADMIN", _next_phone())
    target = _create_user(db_engine, "MEMBER", _next_phone())
    group = _create_group(db_engine, f"Admin Assign Group {uuid.uuid4().hex[:8]}")

    try:
        admin_headers = _auth(_login(client, admin.phone_number)["access_token"])
        old_tokens = _login(client, target.phone_number)

        assign = client.post(
            f"/api/v1/groups/{group.id}/admins",
            json={"user_id": str(target.id)},
            headers=admin_headers,
        )
        assert assign.status_code == 200, assign.text

        assert (
            client.get(
                "/api/v1/auth/me", headers=_auth(old_tokens["access_token"])
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": old_tokens["refresh_token"]},
            ).status_code
            == 401
        )

        new_tokens = _login(client, target.phone_number)
        # Idempotent re-assignment of the same role & group should not revoke tokens
        re_assign = client.post(
            f"/api/v1/groups/{group.id}/admins",
            json={"user_id": str(target.id)},
            headers=admin_headers,
        )
        assert re_assign.status_code == 200, re_assign.text
        assert (
            client.get(
                "/api/v1/auth/me", headers=_auth(new_tokens["access_token"])
            ).status_code
            == 200
        )

        # Removing Group Admin demotes to MEMBER and revokes tokens
        remove = client.delete(
            f"/api/v1/groups/{group.id}/admins/{target.id}",
            headers=admin_headers,
        )
        assert remove.status_code == 200, remove.text

        assert (
            client.get(
                "/api/v1/auth/me", headers=_auth(new_tokens["access_token"])
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": new_tokens["refresh_token"]},
            ).status_code
            == 401
        )
    finally:
        _cleanup_records(db_engine, [admin.id, target.id], [group.id])


def test_group_create_promoting_existing_user_revokes_tokens(client, db_engine):
    admin = _create_user(db_engine, "SUPER_ADMIN", _next_phone())
    target = _create_user(db_engine, "MEMBER", _next_phone())
    created_group_id: uuid.UUID | None = None

    try:
        admin_headers = _auth(_login(client, admin.phone_number)["access_token"])
        old_tokens = _login(client, target.phone_number)

        resp = client.post(
            "/api/v1/groups",
            json={
                "name": f"Promote On Create {uuid.uuid4().hex[:8]}",
                "state": "Madhya Pradesh",
                "city": "Indore",
                "admin_name": target.full_name,
                "admin_phone_number": target.phone_number,
            },
            headers=admin_headers,
        )
        assert resp.status_code in (200, 201), resp.text
        created_group_id = uuid.UUID(resp.json()["data"]["id"])

        assert (
            client.get(
                "/api/v1/auth/me", headers=_auth(old_tokens["access_token"])
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": old_tokens["refresh_token"]},
            ).status_code
            == 401
        )
    finally:
        _cleanup_records(
            db_engine,
            [admin.id, target.id],
            [created_group_id] if created_group_id else [],
        )


def test_delete_group_demotes_admin_and_revokes_tokens(client, db_engine):
    admin = _create_user(db_engine, "SUPER_ADMIN", _next_phone())
    group = _create_group(db_engine, f"Delete Demote Group {uuid.uuid4().hex[:8]}")
    group_admin = _create_user(
        db_engine, "GROUP_ADMIN", _next_phone(), group_id=group.id
    )

    try:
        admin_headers = _auth(_login(client, admin.phone_number)["access_token"])
        ga_tokens = _login(client, group_admin.phone_number)

        assert (
            client.get(
                "/api/v1/auth/me", headers=_auth(ga_tokens["access_token"])
            ).status_code
            == 200
        )

        resp = client.delete(f"/api/v1/groups/{group.id}", headers=admin_headers)
        assert resp.status_code == 200, resp.text

        assert (
            client.get(
                "/api/v1/auth/me", headers=_auth(ga_tokens["access_token"])
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": ga_tokens["refresh_token"]},
            ).status_code
            == 401
        )
    finally:
        _cleanup_records(db_engine, [admin.id, group_admin.id], [group.id])
