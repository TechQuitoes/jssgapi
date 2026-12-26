from __future__ import annotations

import asyncio
import html
import logging
import smtplib
from email.message import EmailMessage
from email.utils import formataddr

from app.config import get_settings
from app.core.exceptions import ServiceUnavailableException

logger = logging.getLogger(__name__)


def smtp_configured() -> bool:
    settings = get_settings()
    return bool(settings.smtp_host and settings.smtp_user and settings.smtp_pass)


def _send_smtp_sync(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    from_name: str,
    from_email: str,
    to_email: str,
    subject: str,
    plain_body: str,
    html_body: str,
) -> None:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((from_name, from_email)) if from_name else from_email
    msg["To"] = to_email
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=15) as server:
            server.login(user, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(user, password)
            server.send_message(msg)


async def send_email(
    *,
    to_email: str,
    subject: str,
    plain_body: str,
    html_body: str,
) -> None:
    """Send an email via the configured SMTP provider (Gmail, Brevo, Resend, etc.)."""
    settings = get_settings()
    host = settings.smtp_host.strip()
    port = settings.smtp_port
    user = settings.smtp_user.strip()
    password = settings.smtp_pass
    from_name = settings.smtp_from_name.strip() or "JSSG"
    from_email = settings.smtp_from_email.strip() or user

    if not (host and user and password and from_email):
        logger.error("SMTP email requested but SMTP settings are incomplete")
        raise ServiceUnavailableException(
            "Email service is not configured. Please contact support."
        )

    try:
        await asyncio.to_thread(
            _send_smtp_sync,
            host=host,
            port=port,
            user=user,
            password=password,
            from_name=from_name,
            from_email=from_email,
            to_email=to_email,
            subject=subject,
            plain_body=plain_body,
            html_body=html_body,
        )
    except ServiceUnavailableException:
        raise
    except Exception:
        logger.exception("Failed to deliver email via SMTP host=%s port=%s", host, port)
        raise ServiceUnavailableException(
            "Unable to send OTP email right now. Please try again later."
        ) from None


async def send_password_reset_otp_email(
    *,
    to_email: str,
    otp: str,
    expiry_minutes: int,
    recipient_name: str | None = None,
) -> None:
    """Send the 6-digit password reset OTP email."""
    subject = "JSSG Password Reset OTP"
    plain_body = (
        f"Your 6-digit OTP to reset your JSSG password is: {otp}. "
        f"It is valid for {expiry_minutes} minutes. "
        "If you did not request this, please ignore this email."
    )

    greeting = (
        f"Namaste {html.escape(recipient_name.strip())},"
        if recipient_name and recipient_name.strip()
        else "Namaste,"
    )
    safe_otp = html.escape(otp)

    html_body = f"""\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{subject}</title>
</head>
<body style="margin:0;padding:0;background-color:#f6f7fb;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1f2937;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="padding:32px 16px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:520px;background-color:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">
          <tr>
            <td style="background-color:#b45309;padding:20px 28px;color:#ffffff;">
              <h1 style="margin:0;font-size:20px;font-weight:700;letter-spacing:0.3px;">JSSG</h1>
              <p style="margin:4px 0 0;font-size:13px;opacity:0.9;">Password Reset Verification</p>
            </td>
          </tr>
          <tr>
            <td style="padding:28px;">
              <p style="margin:0 0 14px;font-size:15px;line-height:1.5;">{greeting}</p>
              <p style="margin:0 0 20px;font-size:15px;line-height:1.6;">
                Use the 6-digit One-Time Password (OTP) below to reset your JSSG account password:
              </p>
              <div style="margin:0 0 22px;padding:16px;background-color:#fffbeb;border:1px dashed #d97706;border-radius:8px;text-align:center;">
                <span style="font-size:32px;font-weight:700;letter-spacing:8px;color:#92400e;font-family:'Courier New',Courier,monospace;">{safe_otp}</span>
              </div>
              <p style="margin:0 0 12px;font-size:14px;line-height:1.5;color:#4b5563;">
                This OTP is valid for <strong>{expiry_minutes} minutes</strong>. Please do not share it with anyone.
              </p>
              <p style="margin:0;font-size:13px;line-height:1.5;color:#6b7280;">
                If you did not request a password reset, you can safely ignore this email.
              </p>
            </td>
          </tr>
          <tr>
            <td style="background-color:#f9fafb;padding:14px 28px;border-top:1px solid #e5e7eb;font-size:12px;color:#9ca3af;text-align:center;">
              JSSG &bull; Automated Security Email
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>
"""
    await send_email(
        to_email=to_email,
        subject=subject,
        plain_body=plain_body,
        html_body=html_body,
    )
