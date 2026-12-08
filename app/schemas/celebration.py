from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator

from app.utils.helpers import format_to_dd_mm_yyyy

_TIME_HH_MM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def _validate_hh_mm(value: str) -> str:
    cleaned = str(value).strip()
    match = _TIME_HH_MM_RE.match(cleaned)
    if not match:
        raise ValueError(
            "auto_wish_time must be in HH:MM 24-hour format (e.g. '08:00')"
        )
    hour = int(match.group(1))
    minute = int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("auto_wish_time must be between 00:00 and 23:59")
    return f"{hour:02d}:{minute:02d}"


def _validate_non_empty_template(value: str) -> str:
    if not str(value).strip():
        raise ValueError("Wish template cannot be empty")
    return str(value)


class CelebrationPersonOut(BaseModel):
    """A member or their spouse, as shown on a celebration card.

    ``photo_url`` is the same URL the member directory uses, and ``id`` is only
    set for a real member row (a spouse read from free text has no row id).
    """

    id: UUID | None = None
    full_name: str | None = None
    photo_url: str | None = None
    date_of_birth: str | None = None
    phone_number: str | None = None

    @field_validator("date_of_birth", mode="before")
    @classmethod
    def _format_dob(cls, v: Any) -> str | None:
        return format_to_dd_mm_yyyy(v)


class CelebrationLocationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    city: str | None = None
    area: str | None = None


class BirthdayOut(BaseModel):
    """One birthday happening today.

    ``occasion`` says whose birthday it is; ``member`` and ``spouse`` always
    carry both people so the app can render the pair in one card.
    """

    occasion: Literal["member_birthday", "spouse_birthday"]
    date: str
    member: CelebrationPersonOut
    spouse: CelebrationPersonOut | None = None
    group_id: UUID | None = None
    group_name: str | None = None
    location: CelebrationLocationOut | None = None
    wish_message_hi: str = ""
    wish_message_en: str = ""

    @field_validator("date", mode="before")
    @classmethod
    def _format_date(cls, v: Any) -> str:
        return format_to_dd_mm_yyyy(v) or str(v)


class AnniversaryOut(BaseModel):
    """One wedding anniversary happening today."""

    occasion: Literal["anniversary"] = "anniversary"
    date: str
    years: int | None = None
    member: CelebrationPersonOut
    spouse: CelebrationPersonOut | None = None
    group_id: UUID | None = None
    group_name: str | None = None
    location: CelebrationLocationOut | None = None
    wish_message_hi: str = ""
    wish_message_en: str = ""

    @field_validator("date", mode="before")
    @classmethod
    def _format_date(cls, v: Any) -> str:
        return format_to_dd_mm_yyyy(v) or str(v)


class CelebrationSettingsOut(BaseModel):
    """Admin-controlled settings for automatic wishes and dynamic templates."""

    auto_wish_enabled: bool = True
    auto_wish_time: str = "08:00"
    send_via_whatsapp: bool = True
    send_via_push_notification: bool = True
    birthday_template_hi: str
    birthday_template_en: str
    anniversary_template_hi: str
    anniversary_template_en: str


class CelebrationSettingsUpdate(BaseModel):
    """Payload to update celebration auto-wish settings and/or message templates."""

    auto_wish_enabled: bool | None = None
    auto_wish_time: str | None = None
    send_via_whatsapp: bool | None = None
    send_via_push_notification: bool | None = None
    birthday_template_hi: str | None = None
    birthday_template_en: str | None = None
    anniversary_template_hi: str | None = None
    anniversary_template_en: str | None = None

    @field_validator("auto_wish_time")
    @classmethod
    def _check_time(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_hh_mm(v)

    @field_validator(
        "birthday_template_hi",
        "birthday_template_en",
        "anniversary_template_hi",
        "anniversary_template_en",
    )
    @classmethod
    def _check_template(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_non_empty_template(v)


class CelebrationAutoWishRunRequest(BaseModel):
    """Optional parameters for triggering the daily auto-wish run."""

    date: str | None = None
    dry_run: bool = False


class CelebrationWishLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    member_id: UUID
    occasion: str
    wish_date: date
    recipient_user_id: UUID | None = None
    recipient_phone: str | None = None
    push_sent: bool
    in_app_saved: bool
    whatsapp_sent: bool
    status: str
    error_details: str | None = None
    details: dict[str, Any] | None = None
    created_at: datetime
