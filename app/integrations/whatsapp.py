"""WhatsApp Business Cloud API adapter for sending approved template wishes."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

_MISSING_MARKERS = frozenset(
    {"na", "n/a", "n.a", "n.a.", "none", "null", "nil", "-", "--"}
)


@dataclass(frozen=True)
class WhatsAppSendResult:
    """Outcome of a single WhatsApp Business API template dispatch."""

    success: bool
    skipped: bool = False
    message_id: str | None = None
    error: str | None = None


def whatsapp_configured() -> bool:
    """True when WhatsApp Business Cloud API credentials are present."""
    settings = get_settings()
    return bool(
        settings.whatsapp_phone_number_id.strip()
        and settings.whatsapp_access_token.strip()
    )


def normalize_whatsapp_phone(phone: str | None) -> str | None:
    """Normalize a phone string to digits-only international format (e.g. 919876543210).

    Returns ``None`` for blank, placeholder (``NA``), or non-phone values.
    """
    if not phone:
        return None
    raw = str(phone).strip()
    if not raw or raw.casefold() in _MISSING_MARKERS:
        return None

    digits = re.sub(r"[^\d]", "", raw)
    if not digits:
        return None

    if len(digits) == 10 and digits[0] in "6789":
        digits = f"91{digits}"
    elif len(digits) == 11 and digits.startswith("0") and digits[1] in "6789":
        digits = f"91{digits[1:]}"

    if not re.fullmatch(r"[0-9]{7,15}", digits):
        return None
    return digits


def _mask_phone(phone: str) -> str:
    if len(phone) <= 4:
        return "***"
    return f"{phone[:2]}****{phone[-4:]}"


async def send_whatsapp_template_message(
    phone_number: str | None,
    *,
    template_name: str,
    language_code: str | None = None,
    body_parameters: list[str] | None = None,
) -> WhatsAppSendResult:
    """Send an approved WhatsApp Business template message via Meta Cloud API.

    Never raises: failures and unconfigured states return a structured
    :class:`WhatsAppSendResult` so callers can record status without interrupting
    push notifications or other members' wishes.
    """
    if not whatsapp_configured():
        logger.warning("WhatsApp Business API skipped: credentials not configured")
        return WhatsAppSendResult(
            success=False,
            skipped=True,
            error="WhatsApp Business API is not configured",
        )

    cleaned_template = (template_name or "").strip()
    if not cleaned_template:
        logger.warning("WhatsApp Business API skipped: template name is empty")
        return WhatsAppSendResult(
            success=False,
            skipped=True,
            error="WhatsApp template name is not configured",
        )

    recipient = normalize_whatsapp_phone(phone_number)
    if not recipient:
        return WhatsAppSendResult(
            success=False,
            skipped=True,
            error="No valid recipient phone number",
        )

    settings = get_settings()
    base = settings.whatsapp_api_base_url.rstrip("/")
    version = settings.whatsapp_api_version.strip("/")
    url = f"{base}/{version}/{settings.whatsapp_phone_number_id.strip()}/messages"

    lang = (language_code or settings.whatsapp_template_language or "hi").strip()
    template_payload: dict[str, Any] = {
        "name": cleaned_template,
        "language": {"code": lang},
    }
    if body_parameters:
        template_payload["components"] = [
            {
                "type": "body",
                "parameters": [
                    {"type": "text", "text": str(param)}
                    for param in body_parameters
                ],
            }
        ]

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": recipient,
        "type": "template",
        "template": template_payload,
    }
    headers = {
        "Authorization": f"Bearer {settings.whatsapp_access_token.strip()}",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(
            timeout=settings.whatsapp_timeout_seconds
        ) as client:
            response = await client.post(url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        logger.warning(
            "WhatsApp API request failed for %s: %s",
            _mask_phone(recipient),
            type(exc).__name__,
        )
        return WhatsAppSendResult(success=False, error=f"Network error: {exc}")
    except Exception as exc:
        logger.exception("Unexpected error sending WhatsApp message")
        return WhatsAppSendResult(success=False, error=str(exc))

    try:
        body = response.json()
    except ValueError:
        body = {}

    if response.status_code >= 400:
        err_msg = ""
        if isinstance(body, dict):
            err_obj = body.get("error")
            if isinstance(err_obj, dict):
                err_msg = str(err_obj.get("message") or "")
        err_detail = err_msg or f"HTTP {response.status_code}"
        logger.warning(
            "WhatsApp API returned %s for %s: %s",
            response.status_code,
            _mask_phone(recipient),
            err_detail,
        )
        return WhatsAppSendResult(success=False, error=err_detail)

    message_id: str | None = None
    if isinstance(body, dict):
        messages = body.get("messages")
        if isinstance(messages, list) and messages and isinstance(messages[0], dict):
            msg_id = messages[0].get("id")
            if msg_id:
                message_id = str(msg_id)

    logger.info(
        "WhatsApp template '%s' sent to %s (message_id=%s)",
        cleaned_template,
        _mask_phone(recipient),
        message_id,
    )
    return WhatsAppSendResult(success=True, message_id=message_id)


async def send_celebration_whatsapp_wish(
    *,
    phone_number: str | None,
    occasion: str,
    recipient_name: str,
    formatted_message: str | None = None,
) -> WhatsAppSendResult:
    """Trigger the configured celebration template message on WhatsApp Business API."""
    settings = get_settings()
    if occasion == "anniversary":
        template_name = (
            settings.whatsapp_anniversary_template_name.strip()
            or "jssg_anniversary_wish"
        )
    else:
        template_name = (
            settings.whatsapp_birthday_template_name.strip()
            or "jssg_birthday_wish"
        )

    param = (
        recipient_name.strip()
        if recipient_name and recipient_name.strip()
        else "Member"
    )
    _ = formatted_message  # Reserved if a template uses full text parameterisation
    return await send_whatsapp_template_message(
        phone_number,
        template_name=template_name,
        language_code=settings.whatsapp_template_language,
        body_parameters=[param],
    )
