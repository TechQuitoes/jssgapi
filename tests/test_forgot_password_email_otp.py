from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.core.security import hash_password, verify_password
from app.database import get_db
from app.integrations.email import send_password_reset_otp_email
from app.main import app
from app.models.password_reset_otp import PasswordResetOtp
from app.models.user import RefreshToken, Role, User


class _FakeExecuteResult:
    def __init__(self, rows: list[object]):
        self._rows = rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def scalars(self):
        return SimpleNamespace(all=lambda: list(self._rows), first=lambda: (self._rows[0] if self._rows else None))


class _InMemoryAuthSession:
    """Minimal AsyncSession test double for forgot-password OTP flows."""

    def __init__(self, users: list[User]):
        self.users = users
        self.members: list[object] = []
        self.otps: list[PasswordResetOtp] = []
        self.refresh_tokens: list[RefreshToken] = []
        self.audit_logs: list[object] = []
        self.committed = False
        self.rolled_back = False

    def add(self, obj: object) -> None:
        if isinstance(obj, PasswordResetOtp):
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()
            if getattr(obj, "created_at", None) is None:
                obj.created_at = datetime.now(UTC)
            if getattr(obj, "attempts", None) is None:
                obj.attempts = 0
            self.otps.append(obj)
        elif isinstance(obj, RefreshToken):
            self.refresh_tokens.append(obj)
        else:
            self.audit_logs.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True

    async def refresh(self, obj: object) -> None:
        return None

    async def execute(self, stmt):
        stmt_str = str(stmt)
        params = stmt.compile().params

        # UPDATE password_reset_otps SET used_at = ...
        if stmt_str.lstrip().upper().startswith("UPDATE PASSWORD_RESET_OTPS"):
            uid = next((v for v in params.values() if isinstance(v, uuid.UUID)), None)
            used_at_val = next((v for v in params.values() if isinstance(v, datetime)), datetime.now(UTC))
            for otp in self.otps:
                if otp.user_id == uid and otp.used_at is None:
                    otp.used_at = used_at_val
            return _FakeExecuteResult([])

        # UPDATE refresh_tokens SET revoked_at = ...
        if stmt_str.lstrip().upper().startswith("UPDATE REFRESH_TOKENS"):
            uid = next((v for v in params.values() if isinstance(v, uuid.UUID)), None)
            revoked_val = next((v for v in params.values() if isinstance(v, datetime)), datetime.now(UTC))
            for rt in self.refresh_tokens:
                if rt.user_id == uid and rt.revoked_at is None:
                    rt.revoked_at = revoked_val
            return _FakeExecuteResult([])

        # SELECT FROM password_reset_otps
        if "FROM password_reset_otps" in stmt_str:
            uid = next((v for v in params.values() if isinstance(v, uuid.UUID)), None)
            unused_only = "used_at IS NULL" in stmt_str
            matches = [
                o
                for o in self.otps
                if o.user_id == uid and (not unused_only or o.used_at is None)
            ]
            matches.sort(key=lambda o: o.created_at, reverse=True)
            return _FakeExecuteResult(matches[:1])

        # SELECT FROM members
        if "FROM members" in stmt_str and "JOIN members" not in stmt_str:
            uid = next((v for v in params.values() if isinstance(v, uuid.UUID)), None)
            if uid is not None:
                matches = [m for m in self.members if getattr(m, "user_id", None) == uid]
                return _FakeExecuteResult(matches[:1])
            return _FakeExecuteResult([])

        # SELECT FROM users JOIN members (contact_email fallback)
        if "FROM users JOIN members" in stmt_str:
            target_email = next(
                (v for v in params.values() if isinstance(v, str) and "@" in v),
                None,
            )
            if target_email:
                for m in self.members:
                    ce = (getattr(m, "contact_email", None) or "").strip().lower()
                    if ce == target_email.strip().lower():
                        u = next((u for u in self.users if u.id == m.user_id and not u.is_deleted), None)
                        if u is not None:
                            return _FakeExecuteResult([u])
            return _FakeExecuteResult([])

        # SELECT FROM users
        if "FROM users" in stmt_str:
            for val in params.values():
                if isinstance(val, uuid.UUID):
                    matches = [u for u in self.users if u.id == val and not u.is_deleted]
                    return _FakeExecuteResult(matches[:1])
                if isinstance(val, str):
                    if "@" in val:
                        matches = [
                            u
                            for u in self.users
                            if not u.is_deleted and (u.email or "").strip().lower() == val.strip().lower()
                        ]
                        return _FakeExecuteResult(matches[:1])
                    matches = [
                        u
                        for u in self.users
                        if not u.is_deleted and u.phone_number == val
                    ]
                    if matches:
                        return _FakeExecuteResult(matches[:1])
            return _FakeExecuteResult([])

        return _FakeExecuteResult([])


def _make_user(
    *,
    email: str | None = "rahul.jain@gmail.com",
    phone_number: str = "+919876543210",
    password: str = "OldPass@123",
    full_name: str = "Rahul Jain",
) -> User:
    role = Role(id=uuid.uuid4(), name="MEMBER", description="MEMBER")
    return User(
        id=uuid.uuid4(),
        email=email,
        phone_number=phone_number,
        password_hash=hash_password(password),
        full_name=full_name,
        is_active=True,
        is_deleted=False,
        is_email_verified=bool(email),
        is_phone_verified=True,
        token_version=1,
        role_id=role.id,
        role=role,
    )


@pytest.fixture
def env_setup(monkeypatch):
    user_with_email = _make_user(
        email="rahul.jain@gmail.com",
        phone_number="+919876543210",
        password="OldPass@123",
    )
    user_without_email = _make_user(
        email=None,
        phone_number="+919876500000",
        password="OldPass@123",
        full_name="No Email User",
    )
    session = _InMemoryAuthSession([user_with_email, user_without_email])
    session.refresh_tokens.append(
        RefreshToken(
            user_id=user_with_email.id,
            token_hash="active-token-hash",
            expires_at=datetime.now(UTC) + timedelta(days=7),
            revoked_at=None,
        )
    )

    sent_emails: list[dict] = []

    async def _fake_send_email(**kwargs):
        sent_emails.append(kwargs)

    monkeypatch.setattr(
        "app.services.auth_service.send_password_reset_otp_email",
        _fake_send_email,
    )
    monkeypatch.setattr("app.main.settings.auto_bootstrap_on_startup", False)
    monkeypatch.setattr("app.main.settings.redis_enabled", False)

    async def _override_get_db():
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise

    app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(app) as client:
            yield SimpleNamespace(
                client=client,
                session=session,
                user_with_email=user_with_email,
                user_without_email=user_without_email,
                sent_emails=sent_emails,
            )
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_send_otp_by_email_success_and_masks_email(env_setup):
    resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"email": "  RAHUL.JAIN@Gmail.com  "},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body == {
        "success": True,
        "message": "OTP sent to your registered email.",
        "masked_email": "r***@gmail.com",
        "expires_in_seconds": 600,
        "retry_after_seconds": 60,
    }
    assert len(env_setup.sent_emails) == 1
    sent = env_setup.sent_emails[0]
    assert sent["to_email"] == "rahul.jain@gmail.com"
    assert sent["otp"].isdigit() and len(sent["otp"]) == 6
    assert 100000 <= int(sent["otp"]) <= 999999
    assert sent["expiry_minutes"] == 10

    # Ensure plain OTP is NEVER stored in DB
    stored = env_setup.session.otps[-1]
    assert stored.email == "rahul.jain@gmail.com"
    assert stored.otp_hash != sent["otp"]
    assert len(stored.otp_hash) == 64


def test_send_otp_by_phone_number_success(env_setup):
    resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"phone_number": "9876543210"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["masked_email"] == "r***@gmail.com"
    assert len(env_setup.sent_emails) == 1


def test_send_otp_missing_identifier_returns_400(env_setup):
    resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"email": "   ", "phone_number": ""},
    )
    assert resp.status_code == 400


def test_send_otp_user_not_found_returns_404(env_setup):
    resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"email": "unknown@example.com"},
    )
    assert resp.status_code == 404
    assert resp.json()["message"] == "No account found with this email or mobile number."


def test_send_otp_user_without_email_returns_400(env_setup):
    resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"phone_number": "9876500000"},
    )
    assert resp.status_code == 400
    assert resp.json()["message"] == (
        "No email is linked to this account. Please contact your Group Admin to reset your password."
    )


def test_send_otp_cooldown_returns_429(env_setup):
    first = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"email": "rahul.jain@gmail.com"},
    )
    assert first.status_code == 200

    second = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"email": "rahul.jain@gmail.com"},
    )
    assert second.status_code == 429
    body = second.json()
    assert body["message"] == "Please wait before requesting a new OTP."
    assert 1 <= body["retry_after_seconds"] <= 60


def test_reset_password_full_happy_path_and_revokes_tokens(env_setup):
    send_resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"phone_number": "9876543210"},
    )
    assert send_resp.status_code == 200
    otp = env_setup.sent_emails[-1]["otp"]

    reset_resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/reset",
        json={
            "phone_number": "9876543210",
            "otp": otp,
            "password": "NewPassword@1",
            "confirm_password": "NewPassword@1",
        },
    )
    assert reset_resp.status_code == 200, reset_resp.text
    assert reset_resp.json() == {
        "success": True,
        "message": "Password reset successfully.",
    }

    user = env_setup.user_with_email
    assert verify_password("NewPassword@1", user.password_hash)
    assert not verify_password("OldPass@123", user.password_hash)
    assert env_setup.session.otps[-1].used_at is not None
    assert user.token_version == 2
    assert env_setup.session.refresh_tokens[0].revoked_at is not None

    # Reusing the same OTP fails with "Please request a new OTP."
    reuse_resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/reset",
        json={
            "phone_number": "9876543210",
            "otp": otp,
            "password": "AnotherPassword@1",
            "confirm_password": "AnotherPassword@1",
        },
    )
    assert reuse_resp.status_code == 400
    assert reuse_resp.json()["message"] == "Please request a new OTP."


def test_reset_password_wrong_otp_and_max_attempts_429(env_setup):
    send_resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"email": "rahul.jain@gmail.com"},
    )
    assert send_resp.status_code == 200
    real_otp = env_setup.sent_emails[-1]["otp"]
    wrong_otp = "000000" if real_otp != "000000" else "999999"

    for attempt in range(1, 6):
        resp = env_setup.client.post(
            "/api/v1/auth/forgot-password/reset",
            json={
                "email": "rahul.jain@gmail.com",
                "otp": wrong_otp,
                "password": "NewPassword@1",
                "confirm_password": "NewPassword@1",
            },
        )
        assert resp.status_code == 400
        assert resp.json()["message"] == "Invalid OTP. Please try again."
        assert env_setup.session.otps[-1].attempts == attempt

    # 6th attempt hits OTP_MAX_ATTEMPTS even with valid OTP
    locked = env_setup.client.post(
        "/api/v1/auth/forgot-password/reset",
        json={
            "email": "rahul.jain@gmail.com",
            "otp": real_otp,
            "password": "NewPassword@1",
            "confirm_password": "NewPassword@1",
        },
    )
    assert locked.status_code == 429
    assert locked.json()["message"] == "Too many wrong attempts. Please request a new OTP."


def test_reset_password_expired_otp_returns_400(env_setup):
    send_resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"email": "rahul.jain@gmail.com"},
    )
    assert send_resp.status_code == 200
    otp = env_setup.sent_emails[-1]["otp"]
    env_setup.session.otps[-1].expires_at = datetime.now(UTC) - timedelta(seconds=1)

    resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/reset",
        json={
            "email": "rahul.jain@gmail.com",
            "otp": otp,
            "password": "NewPassword@1",
            "confirm_password": "NewPassword@1",
        },
    )
    assert resp.status_code == 400
    assert resp.json()["message"] == "OTP has expired. Please request a new OTP."


def test_reset_password_validation_errors(env_setup):
    # Password mismatch
    mismatch = env_setup.client.post(
        "/api/v1/auth/forgot-password/reset",
        json={
            "email": "rahul.jain@gmail.com",
            "otp": "482913",
            "password": "NewPassword@1",
            "confirm_password": "DifferentPassword@1",
        },
    )
    assert mismatch.status_code == 400
    assert mismatch.json()["message"] == "Password and confirm password do not match."

    # Password too short
    short_pw = env_setup.client.post(
        "/api/v1/auth/forgot-password/reset",
        json={
            "email": "rahul.jain@gmail.com",
            "otp": "482913",
            "password": "short",
            "confirm_password": "short",
        },
    )
    assert short_pw.status_code == 400
    assert short_pw.json()["message"] == "Password must be at least 8 characters long."

    # Invalid OTP format
    bad_otp = env_setup.client.post(
        "/api/v1/auth/forgot-password/reset",
        json={
            "email": "rahul.jain@gmail.com",
            "otp": "12ab",
            "password": "NewPassword@1",
            "confirm_password": "NewPassword@1",
        },
    )
    assert bad_otp.status_code == 400
    assert bad_otp.json()["message"] == "OTP must be a 6-digit number."


@pytest.mark.asyncio
async def test_smtp_email_delivery_starttls(monkeypatch):
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "smtp_host", "smtp.gmail.com")
    monkeypatch.setattr(settings, "smtp_port", 587)
    monkeypatch.setattr(settings, "smtp_user", "noreply@jssg.cloud")
    monkeypatch.setattr(settings, "smtp_pass", "app-password")
    monkeypatch.setattr(settings, "smtp_from_name", "JSSG")
    monkeypatch.setattr(settings, "smtp_from_email", "noreply@jssg.cloud")

    mock_server = MagicMock()
    mock_smtp_cls = MagicMock()
    mock_smtp_cls.return_value.__enter__.return_value = mock_server
    monkeypatch.setattr("app.integrations.email.smtplib.SMTP", mock_smtp_cls)

    await send_password_reset_otp_email(
        to_email="user@example.com",
        otp="482913",
        expiry_minutes=10,
        recipient_name="Rahul Jain",
    )

    mock_smtp_cls.assert_called_once_with("smtp.gmail.com", 587, timeout=15)
    mock_server.starttls.assert_called_once()
    mock_server.login.assert_called_once_with("noreply@jssg.cloud", "app-password")
    mock_server.send_message.assert_called_once()
    sent_msg = mock_server.send_message.call_args[0][0]
    assert sent_msg["Subject"] == "JSSG Password Reset OTP"
    assert sent_msg["To"] == "user@example.com"
    plain_part = sent_msg.get_body(preferencelist=("plain",)).get_content()
    html_part = sent_msg.get_body(preferencelist=("html",)).get_content()
    assert "482913" in plain_part
    assert "valid for 10 minutes" in plain_part
    assert "482913" in html_part
    assert "10 minutes" in html_part


def test_openapi_deprecated_and_active_auth_routes():
    schema = app.openapi()
    paths = schema["paths"]

    assert "/api/v1/auth/forgot-password/send-otp" in paths
    assert "/api/v1/auth/forgot-password/verify-otp" in paths
    assert "/api/v1/auth/forgot-password/reset" in paths
    assert paths["/api/v1/auth/login/otp"]["post"].get("deprecated") is True
    assert paths["/api/v1/auth/reset-password"]["post"].get("deprecated") is True
    assert "/api/v1/auth/register" in paths
    assert "/api/v1/auth/register-guest" in paths
    assert "/api/v1/auth/login" in paths


def test_send_otp_resend_invalidates_previous_otp(env_setup):
    first = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"email": "rahul.jain@gmail.com"},
    )
    assert first.status_code == 200
    first_otp = env_setup.sent_emails[-1]["otp"]

    # Simulate cooldown elapsed
    env_setup.session.otps[0].created_at = datetime.now(UTC) - timedelta(seconds=61)

    second = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"email": "rahul.jain@gmail.com"},
    )
    assert second.status_code == 200
    second_otp = env_setup.sent_emails[-1]["otp"]
    assert env_setup.session.otps[0].used_at is not None

    # Old OTP must no longer work (only latest unused OTP is checked)
    if first_otp != second_otp:
        old_attempt = env_setup.client.post(
            "/api/v1/auth/forgot-password/reset",
            json={
                "email": "rahul.jain@gmail.com",
                "otp": first_otp,
                "password": "NewPassword@1",
                "confirm_password": "NewPassword@1",
            },
        )
        assert old_attempt.status_code == 400
        assert old_attempt.json()["message"] == "Invalid OTP. Please try again."

    ok_attempt = env_setup.client.post(
        "/api/v1/auth/forgot-password/reset",
        json={
            "email": "rahul.jain@gmail.com",
            "otp": second_otp,
            "password": "NewPassword@1",
            "confirm_password": "NewPassword@1",
        },
    )
    assert ok_attempt.status_code == 200


@pytest.mark.asyncio
async def test_smtp_email_delivery_ssl_port_465(monkeypatch):
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "smtp_host", "smtp.resend.com")
    monkeypatch.setattr(settings, "smtp_port", 465)
    monkeypatch.setattr(settings, "smtp_user", "resend")
    monkeypatch.setattr(settings, "smtp_pass", "re_test_key")
    monkeypatch.setattr(settings, "smtp_from_name", "JSSG")
    monkeypatch.setattr(settings, "smtp_from_email", "noreply@jssg.cloud")

    mock_server = MagicMock()
    mock_smtp_ssl_cls = MagicMock()
    mock_smtp_ssl_cls.return_value.__enter__.return_value = mock_server
    monkeypatch.setattr("app.integrations.email.smtplib.SMTP_SSL", mock_smtp_ssl_cls)

    await send_password_reset_otp_email(
        to_email="user@example.com",
        otp="654321",
        expiry_minutes=10,
    )

    mock_smtp_ssl_cls.assert_called_once_with("smtp.resend.com", 465, timeout=15)
    mock_server.login.assert_called_once_with("resend", "re_test_key")
    mock_server.send_message.assert_called_once()


def test_registration_and_guest_registration_do_not_require_id_token():
    from app.schemas.auth import RegisterGuestRequest, RegisterRequest

    reg = RegisterRequest(
        full_name="Test Member",
        email="member@example.com",
        phone_number="9876543210",
        password="Password@1",
        confirm_password="Password@1",
    )
    assert reg.id_token is None

    guest = RegisterGuestRequest(
        full_name="Test Guest",
        phone_number="9876543210",
        password="Password@1",
        confirm_password="Password@1",
    )
    assert guest.phone_number == "9876543210"


def test_verify_otp_success_keeps_otp_usable_for_reset_by_email_and_phone(env_setup):
    send_resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"phone_number": "9876543210"},
    )
    assert send_resp.status_code == 200
    otp = env_setup.sent_emails[-1]["otp"]

    verify_resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"phone_number": "9876543210", "otp": otp},
    )
    assert verify_resp.status_code == 200, verify_resp.text
    assert verify_resp.json() == {"success": True, "message": "OTP verified."}
    # Must NOT mark used_at yet so /reset still works
    assert env_setup.session.otps[-1].used_at is None

    # Also verifies with email identifier
    verify_email_resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"email": "RAHUL.JAIN@Gmail.com", "otp": otp},
    )
    assert verify_email_resp.status_code == 200
    assert env_setup.session.otps[-1].used_at is None

    # Now /reset succeeds and consumes the OTP
    reset_resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/reset",
        json={
            "phone_number": "9876543210",
            "otp": otp,
            "password": "NewPassword@1",
            "confirm_password": "NewPassword@1",
        },
    )
    assert reset_resp.status_code == 200
    assert env_setup.session.otps[-1].used_at is not None


def test_verify_otp_wrong_expired_no_record_and_max_attempts(env_setup):
    # No active OTP record -> 400
    no_record = env_setup.client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"email": "rahul.jain@gmail.com", "otp": "482913"},
    )
    assert no_record.status_code == 400
    assert no_record.json()["message"] == "Please request a new OTP."

    # Missing identifier -> 400
    no_id = env_setup.client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"otp": "482913"},
    )
    assert no_id.status_code == 400

    # User not found -> 404
    not_found = env_setup.client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"email": "missing@example.com", "otp": "482913"},
    )
    assert not_found.status_code == 404

    # Send OTP and test wrong attempts -> 400 then 429
    send_resp = env_setup.client.post(
        "/api/v1/auth/forgot-password/send-otp",
        json={"email": "rahul.jain@gmail.com"},
    )
    assert send_resp.status_code == 200
    real_otp = env_setup.sent_emails[-1]["otp"]
    wrong_otp = "000000" if real_otp != "000000" else "999999"

    for attempt in range(1, 6):
        wrong_resp = env_setup.client.post(
            "/api/v1/auth/forgot-password/verify-otp",
            json={"email": "rahul.jain@gmail.com", "otp": wrong_otp},
        )
        assert wrong_resp.status_code == 400
        assert wrong_resp.json()["success"] is False
        assert wrong_resp.json()["message"] == "Invalid OTP. Please try again."
        assert env_setup.session.otps[-1].attempts == attempt

    # 6th attempt hits max attempts -> 429 even with real OTP
    locked = env_setup.client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"email": "rahul.jain@gmail.com", "otp": real_otp},
    )
    assert locked.status_code == 429
    assert locked.json()["success"] is False
    assert locked.json()["message"] == "Too many wrong attempts. Please request a new OTP."

    # Expired OTP -> 400
    env_setup.session.otps[-1].attempts = 0
    env_setup.session.otps[-1].expires_at = datetime.now(UTC) - timedelta(seconds=1)
    expired = env_setup.client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"email": "rahul.jain@gmail.com", "otp": real_otp},
    )
    assert expired.status_code == 400
    assert expired.json()["success"] is False
    assert expired.json()["message"] == "OTP has expired. Please request a new OTP."
