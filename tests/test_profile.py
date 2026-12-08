from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select, update
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.main import app
from app.models.media import Media, MediaObject
from app.models.member import Member
from app.models.user import User


class _CdnStorage:
    """Storage backend that hands back a public CDN URL, like R2 does."""

    available = True
    serves_public_urls = True

    def __init__(self, url: str):
        self._url = url

    def upload_bytes(self, object_key, data, mime_type):
        return self._url

    def read_bytes(self, object_key):
        return b""

    def delete_object(self, object_key):
        return None


class _ServingStorage:
    """In-memory storage with no public URL, so the app serves the bytes.

    ``media.url`` then points at the ``/api/v1/media/.../content`` route, which
    is what the photo-link test needs to fetch - and it keeps that test off the
    real bucket.
    """

    available = True
    serves_public_urls = False

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def upload_bytes(self, object_key, data, mime_type):
        self.objects[object_key] = data
        return object_key

    def read_bytes(self, object_key):
        return self.objects[object_key]

    def delete_object(self, object_key):
        self.objects.pop(object_key, None)
        return None


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _mock_firebase(monkeypatch):
    def verify_id_token(id_token: str) -> dict:
        return {"uid": f"profile-{id_token}", "phone_number": id_token}

    monkeypatch.setattr(
        "app.services.auth_service.firebase_verify_id_token", verify_id_token
    )


def _psycopg_url() -> str:
    return get_settings().database_url.replace(
        "postgresql+asyncpg://", "postgresql+psycopg2://"
    )


def _next_phone() -> str:
    return f"+916{str(time.time_ns())[-9:]}"


def _cleanup(phones: list[str]) -> None:
    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    try:
        with engine.connect() as connection:
            all_phones = list(phones)
            for p in phones:
                cleaned = p.strip().replace(" ", "").replace("-", "")
                all_phones.append(cleaned)
                if cleaned.startswith("+91"):
                    all_phones.append(cleaned[3:])
                else:
                    all_phones.append(f"+91{cleaned}")
            user_ids = select(User.id).where(User.phone_number.in_(all_phones))
            # Media blobs live outside the media row on the Postgres backend,
            # so they have to be purged explicitly.
            object_keys = select(Media.r2_object_key).where(
                Media.uploaded_by.in_(user_ids)
            )
            connection.execute(
                delete(MediaObject).where(MediaObject.object_key.in_(object_keys))
            )
            connection.execute(delete(Media).where(Media.uploaded_by.in_(user_ids)))
            connection.execute(delete(User).where(User.phone_number.in_(all_phones)))
            connection.commit()
    finally:
        engine.dispose()


def _approve_user(phone: str) -> None:
    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    with engine.connect() as conn:
        u = conn.execute(
            select(User.id).where(
                (User.phone_number == phone)
                | (User.phone_number == phone.removeprefix("+91"))
            )
        ).scalar_one_or_none()
        if u:
            conn.execute(update(User).where(User.id == u).values(is_active=True))
            conn.execute(
                update(Member).where(Member.user_id == u).values(
                    membership_status="APPROVED"
                )
            )
            conn.commit()
    engine.dispose()


def _delete_members(phones: list[str]) -> None:
    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    try:
        with engine.connect() as connection:
            user_ids = select(User.id).where(User.phone_number.in_(phones))
            connection.execute(delete(Member).where(Member.user_id.in_(user_ids)))
            connection.commit()
    finally:
        engine.dispose()


def _register(client: TestClient, phone: str) -> str:
    response = client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Profile Test User",
            "email": None,
            "password": "V3ryStr0ng!Pass",
            "phone_number": phone.removeprefix("+91"),
            "confirm_password": "V3ryStr0ng!Pass",
        },
    )
    assert response.status_code == 200, response.text
    _approve_user(phone)
    login_resp = client.post(
        "/api/v1/auth/login",
        json={"phone_number": phone, "password": "V3ryStr0ng!Pass"},
    )
    assert login_resp.status_code == 200, login_resp.text
    return login_resp.json()["tokens"]["access_token"]


def test_profile_requires_authentication(client: TestClient):
    response = client.get("/api/v1/profile")
    assert response.status_code == 401


def test_profile_get_returns_the_complete_shape(client: TestClient):
    phone = _next_phone()
    try:
        token = _register(client, phone)
        response = client.get(
            "/api/v1/profile", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["success"] is True
        assert set(body["profile"]) == {
            "full_name",
            "member_dob",
            "blood_group",
            "member_photo_link",
            "spouse_name",
            "spouse_mobile",
            "spouse_dob",
            "spouse_photo_link",
            "spouse_education",
            "spouse_occupation",
            "spouse_blood_group",
            "anniversary_date",
            "family_member_count",
            "son_name",
            "son_dob",
            "son_education",
            "son_occupation",
            "daughter_name",
            "daughter_dob",
            "daughter_education",
            "daughter_occupation",
            "unmarried_son1_details",
            "unmarried_son1_dob",
            "unmarried_son1_education",
            "unmarried_son1_occupation",
            "unmarried_son2_details",
            "unmarried_son2_dob",
            "unmarried_son2_education",
            "unmarried_son2_occupation",
            "unmarried_son3_details",
            "unmarried_son3_dob",
            "unmarried_son3_education",
            "unmarried_son3_occupation",
            "unmarried_daughter1_details",
            "unmarried_daughter1_dob",
            "unmarried_daughter1_education",
            "unmarried_daughter1_occupation",
            "unmarried_daughter2_details",
            "unmarried_daughter2_dob",
            "unmarried_daughter2_education",
            "unmarried_daughter2_occupation",
            "unmarried_daughter3_details",
            "unmarried_daughter3_dob",
            "unmarried_daughter3_education",
            "unmarried_daughter3_occupation",
            "member_education",
            "member_occupation",
            "company_name",
            "business_address",
            "business_designation",
            "group_designation",
            "social_group_name",
            "social_group_association_name",
            "interest_fields",
            "address",
            "city",
            "area",
            "phone_number",
            "email",
            "membership_number",
            "group_id",
            "group_name",
            "groups",
            "group_memberships",
        }
        assert body["profile"]["full_name"] == "Profile Test User"
        assert body["data"] == body["profile"]
        assert isinstance(body["data"]["groups"], list)
        assert isinstance(body["data"]["group_memberships"], list)
    finally:
        _cleanup([phone, "+91 99999 99999"])


def test_profile_update_is_partial_and_preserves_values(client: TestClient):
    phone = _next_phone()
    try:
        token = _register(client, phone)
        headers = {"Authorization": f"Bearer {token}"}
        update = client.put(
            "/api/v1/profile",
            headers=headers,
            json={
                "full_name": "Updated Profile User",
                "spouse_name": "Spouse User",
                "spouse_dob": "not-a-strict-date",
                "phone_number": "+91 99999 99999",
                "address": "Updated address",
            },
        )
        assert update.status_code == 200, update.text
        assert update.json() == {
            "success": True,
            "message": "Profile updated successfully",
        }

        profile = client.get("/api/v1/profile", headers=headers).json()["profile"]
        assert profile["full_name"] == "Updated Profile User"
        assert profile["spouse_name"] == "Spouse User"
        assert profile["spouse_dob"] == "not-a-strict-date"
        assert profile["phone_number"] == "+91 99999 99999"
        assert profile["address"] == "Updated address"
        assert profile["member_education"] is None

        clear = client.put(
            "/api/v1/profile", headers=headers, json={"email": None}
        )
        assert clear.status_code == 200, clear.text
        profile = client.get("/api/v1/profile", headers=headers).json()["profile"]
        assert profile["email"] is None
        assert profile["full_name"] == "Updated Profile User"
    finally:
        _cleanup([phone, "+91 99999 99999"])


def test_profile_update_accepts_all_profile_fields(client: TestClient):
    phone = _next_phone()
    values = {
        "full_name": "Full Profile Name",
        "member_dob": "1980-01-02",
        "blood_group": "O+",
        "member_photo_link": "https://cdn.example.test/member.jpg",
        "spouse_name": "Spouse Name",
        "spouse_mobile": "+91 90000 00001",
        "spouse_dob": "1981-02-03",
        "spouse_photo_link": "https://cdn.example.test/spouse.jpg",
        "spouse_education": "Master's degree",
        "spouse_occupation": "Teacher",
        "spouse_blood_group": "B+",
        "anniversary_date": "2010-03-04",
        "family_member_count": "4",
        "son_name": "Son Name",
        "son_dob": "2010-04-05",
        "son_education": "Graduate",
        "son_occupation": "Engineer",
        "daughter_name": "Daughter Name",
        "daughter_dob": "2012-05-06",
        "daughter_education": "Graduate",
        "daughter_occupation": "Doctor",
        # Slot 1 has two spellings; they are mirrored, so both must read back
        # the same values.
        "unmarried_son1_details": "Son Name",
        "unmarried_son1_dob": "2010-04-05",
        "unmarried_son1_education": "Graduate",
        "unmarried_son1_occupation": "Engineer",
        "unmarried_son2_details": "Second Son",
        "unmarried_son2_dob": "2011-06-07",
        "unmarried_son2_education": "Bachelor's degree",
        "unmarried_son2_occupation": "Student",
        "unmarried_son3_details": "Third Son",
        "unmarried_son3_dob": "2013-08-09",
        "unmarried_son3_education": "School",
        "unmarried_son3_occupation": "Student",
        "unmarried_daughter1_details": "Daughter Name",
        "unmarried_daughter1_dob": "2012-05-06",
        "unmarried_daughter1_education": "Graduate",
        "unmarried_daughter1_occupation": "Doctor",
        "unmarried_daughter2_details": "Second Daughter",
        "unmarried_daughter2_dob": "2014-10-11",
        "unmarried_daughter2_education": "School",
        "unmarried_daughter2_occupation": "Student",
        "unmarried_daughter3_details": "Third Daughter",
        "unmarried_daughter3_dob": "2016-12-01",
        "unmarried_daughter3_education": "School",
        "unmarried_daughter3_occupation": "Student",
        "member_education": "Bachelor's degree",
        "member_occupation": "Business",
        "company_name": "Example Company",
        "business_address": "7 Commerce House, Example City",
        "business_designation": "Director",
        "group_designation": "Secretary",
        "social_group_name": "Example Group",
        "interest_fields": "Music, travel",
        "address": "Example address",
        "city": "Example City",
        "area": "Example Area",
        "phone_number": "+91 90000 00002",
        "email": "profile@example.test",
    }
    try:
        token = _register(client, phone)
        headers = {"Authorization": f"Bearer {token}"}
        response = client.put("/api/v1/profile", headers=headers, json=values)
        assert response.status_code == 200, response.text
        profile = client.get("/api/v1/profile", headers=headers).json()["profile"]
        assert profile == values
    finally:
        _cleanup([phone, "+91 90000 00002"])


def test_profile_accepts_long_values_without_column_overflow(client: TestClient):
    phone = _next_phone()
    values = {
        "full_name": "N" * 300,
        "email": "e" * 300,
        "phone_number": "+91 " + "9" * 40,
        "spouse_name": "S" * 300,
        "spouse_mobile": "+91 " + "8" * 40,
        "company_name": "C" * 300,
    }
    try:
        token = _register(client, phone)
        headers = {"Authorization": f"Bearer {token}"}
        response = client.put("/api/v1/profile", headers=headers, json=values)
        assert response.status_code == 200, response.text
        profile = client.get("/api/v1/profile", headers=headers).json()["profile"]
        for field, value in values.items():
            assert profile[field] == value
    finally:
        _cleanup([phone, "+91 99999 99999"])


def test_profile_returns_not_found_without_member(client: TestClient):
    phone = _next_phone()
    try:
        token = _register(client, phone)
        _delete_members([phone])
        response = client.get(
            "/api/v1/profile", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 404
        assert response.json() == {
            "success": False,
            "message": "प्रोफाइल नहीं मिला",
            "error_code": "PROFILE_NOT_FOUND",
        }
    finally:
        _cleanup([phone, "+91 99999 99999"])


def test_profile_update_returns_not_found_without_member(client: TestClient):
    phone = _next_phone()
    try:
        token = _register(client, phone)
        _delete_members([phone])
        response = client.put(
            "/api/v1/profile",
            headers={"Authorization": f"Bearer {token}"},
            json={"full_name": "Should Not Persist"},
        )
        assert response.status_code == 404
        assert response.json() == {
            "success": False,
            "message": "प्रोफाइल नहीं मिला",
            "error_code": "PROFILE_NOT_FOUND",
        }
    finally:
        _cleanup([phone, "+91 99999 99999"])


def test_profile_update_ignores_fields_that_are_not_sent(client: TestClient):
    phone = _next_phone()
    try:
        token = _register(client, phone)
        headers = {"Authorization": f"Bearer {token}"}
        first = client.put(
            "/api/v1/profile",
            headers=headers,
            json={"address": "Keep me", "spouse_name": "Keep spouse"},
        )
        assert first.status_code == 200, first.text

        # A payload touching one field must not null out the others.
        second = client.put(
            "/api/v1/profile",
            headers=headers,
            json={"phone_number": "+91 88888 88888"},
        )
        assert second.status_code == 200, second.text

        profile = client.get("/api/v1/profile", headers=headers).json()["profile"]
        assert profile["address"] == "Keep me"
        assert profile["spouse_name"] == "Keep spouse"
        assert profile["phone_number"] == "+91 88888 88888"
    finally:
        _cleanup([phone, "+91 99999 99999"])


def test_profile_photo_rejects_invalid_type(client: TestClient):
    phone = _next_phone()
    try:
        token = _register(client, phone)
        response = client.post(
            "/api/v1/profile/photo",
            headers={"Authorization": f"Bearer {token}"},
            files={"photo": ("profile.gif", b"not-an-image", "image/gif")},
        )
        assert response.status_code == 400
        assert response.json() == {
            "success": False,
            "message": "गलत फोटो फ़ाइल",
        }
    finally:
        _cleanup([phone, "+91 99999 99999"])


def test_profile_photo_uploads_and_updates_profile(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    phone = _next_phone()
    try:
        token = _register(client, phone)

        monkeypatch.setattr(
            "app.services.media_service.get_storage",
            lambda: _CdnStorage("https://cdn.example.test/profile-photo.jpg"),
        )
        response = client.post(
            "/api/v1/profile/photo",
            headers={"Authorization": f"Bearer {token}"},
            files={"photo": ("profile.jpg", b"jpeg-content", "image/jpeg")},
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "success": True,
            "photo_link": "https://cdn.example.test/profile-photo.jpg",
        }
        profile = client.get(
            "/api/v1/profile", headers={"Authorization": f"Bearer {token}"}
        ).json()["profile"]
        assert profile["member_photo_link"] == "https://cdn.example.test/profile-photo.jpg"
    finally:
        _cleanup([phone, "+91 99999 99999"])


def test_profile_photo_sanitizes_long_filenames(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    phone = _next_phone()
    try:
        token = _register(client, phone)

        monkeypatch.setattr(
            "app.services.media_service.get_storage",
            lambda: _CdnStorage("https://cdn.example.test/long-profile-photo.jpg"),
        )
        response = client.post(
            "/api/v1/profile/photo",
            headers={"Authorization": f"Bearer {token}"},
            files={"photo": (f"{'a' * 300}.jpg", b"jpeg-content", "image/jpeg")},
        )
        assert response.status_code == 200, response.text
        assert response.json()["photo_link"] == (
            "https://cdn.example.test/long-profile-photo.jpg"
        )
    finally:
        _cleanup([phone, "+91 99999 99999"])


def test_profile_photo_url_actually_serves_the_image(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """Regression guard: the stored photo_link must be a fetchable URL.

    Previously an unconfigured environment returned '/dev-media/<key>' - a path
    with no route behind it - so the photo_link was stored but never rendered.
    The storage backend is stubbed so the link points at this app's own media
    route instead of whatever bucket the environment happens to have.
    """
    phone = _next_phone()
    try:
        token = _register(client, phone)
        # One instance: the upload and the later read must see the same bytes.
        storage = _ServingStorage()
        monkeypatch.setattr(
            "app.services.media_service.get_storage", lambda: storage
        )

        response = client.post(
            "/api/v1/profile/photo",
            headers={"Authorization": f"Bearer {token}"},
            files={"photo": ("profile.jpg", b"jpeg-content", "image/jpeg")},
        )
        assert response.status_code == 200, response.text
        photo_link = response.json()["photo_link"]
        assert photo_link.startswith("http://")
        assert "/api/v1/media/" in photo_link

        # No auth needed: profile photos are public media.
        content = client.get(photo_link[len("http://testserver") :])
        assert content.status_code == 200, content.text
        assert content.content == b"jpeg-content"
        assert content.headers["content-type"] == "image/jpeg"
        assert content.headers["x-content-type-options"] == "nosniff"

        profile = client.get(
            "/api/v1/profile", headers={"Authorization": f"Bearer {token}"}
        ).json()["profile"]
        assert profile["member_photo_link"] == photo_link
    finally:
        _cleanup([phone, "+91 99999 99999"])


def test_profile_photo_rejects_files_over_five_megabytes(client: TestClient):
    phone = _next_phone()
    try:
        token = _register(client, phone)
        response = client.post(
            "/api/v1/profile/photo",
            headers={"Authorization": f"Bearer {token}"},
            files={
                "photo": (
                    "profile.jpg",
                    b"x" * (5 * 1024 * 1024 + 1),
                    "image/jpeg",
                )
            },
        )
        assert response.status_code == 400
        assert response.json()["message"] == "गलत फोटो फ़ाइल"
    finally:
        _cleanup([phone, "+91 99999 99999"])


def test_profile_update_phone_number_updates_user_and_allows_login(client: TestClient):
    old_phone = _next_phone()
    new_phone = _next_phone()
    try:
        token = _register(client, old_phone)
        headers = {"Authorization": f"Bearer {token}"}

        # Update profile with new phone number
        resp = client.put(
            "/api/v1/profile",
            headers=headers,
            json={"phone_number": new_phone},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["success"] is True

        # Verify users table in database was updated
        engine = create_engine(_psycopg_url(), poolclass=NullPool)
        with engine.connect() as conn:
            user_phone = conn.execute(
                select(User.phone_number).where(User.phone_number == new_phone)
            ).scalar_one_or_none()
            assert user_phone == new_phone

            old_user_phone = conn.execute(
                select(User.phone_number).where(User.phone_number == old_phone)
            ).scalar_one_or_none()
            assert old_user_phone is None
        engine.dispose()

        # Login with new phone number succeeds
        login_new = client.post(
            "/api/v1/auth/login",
            json={"phone_number": new_phone, "password": "V3ryStr0ng!Pass"},
        )
        assert login_new.status_code == 200, login_new.text
        assert login_new.json()["user"]["phone_number"] == new_phone

        # Login with old phone number fails
        login_old = client.post(
            "/api/v1/auth/login",
            json={"phone_number": old_phone, "password": "V3ryStr0ng!Pass"},
        )
        assert login_old.status_code == 401
    finally:
        _cleanup([old_phone, new_phone])


def test_profile_update_phone_number_duplicate_conflict(client: TestClient):
    user1_phone = _next_phone()
    user2_phone = _next_phone()
    try:
        _register(client, user1_phone)
        token2 = _register(client, user2_phone)
        headers2 = {"Authorization": f"Bearer {token2}"}

        # User 2 tries to change their phone number to User 1's phone number
        resp = client.put(
            "/api/v1/profile",
            headers=headers2,
            json={"phone_number": user1_phone},
        )
        assert resp.status_code == 409, resp.text
        assert "already exists" in resp.json()["detail"].lower()
    finally:
        _cleanup([user1_phone, user2_phone])
