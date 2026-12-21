"""Today's birthdays, wedding anniversaries, wish templates, and settings.

A member's own date of birth is a column (``members.date_of_birth``), but a
spouse's date of birth and the marriage anniversary are profile values that
were imported from the registration sheet, so they live in
``members.profile_data`` (and, for a spouse, may also sit on the ``family_members``
row). Dates arrive in two spellings - ISO ``YYYY-MM-DD`` written by this API and
the sheet's ``DD/MM/YYYY`` - so both are accepted and anything unparseable is
skipped rather than failing the request.

The SQL pass only narrows the candidate set (it would miss a legacy
``DD/MM/YYYY`` value if it tried to match exactly); the authority is the fully
built profile, which resolves every fallback the member directory already
applies.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import time
from datetime import date, datetime
from threading import Lock
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.constants import AuditAction
from app.core.redis import redis_client
from app.core.scope import AccessScope
from app.models.family import FamilyMember
from app.models.member import Member
from app.models.member_group import MemberGroupMembership
from app.schemas.celebration import (
    AnniversaryOut,
    BirthdayOut,
    CelebrationLocationOut,
    CelebrationPersonOut,
    CelebrationSettingsOut,
    CelebrationSettingsUpdate,
)
from app.services.audit_service import AuditService
from app.services.profile_service import ProfileService
from app.utils.helpers import parse_any_date

#: Key in ``app_settings`` for celebration auto-wish config and templates.
CELEBRATION_SETTINGS_KEY = "celebration_settings"

DEFAULT_GROUP_NAME = "JSSG Unity Group"

DEFAULT_BIRTHDAY_TEMPLATE_HI = (
    "🎂 प्रिय {name} जी,\n\n"
    "JSSG Unity Group की ओर से आपको जन्मदिन की हार्दिक शुभकामनाएँ! 🎉\n\n"
    "ईश्वर से प्रार्थना है कि आपका जीवन खुशियों, अच्छे स्वास्थ्य, सुख और सफलता से भरा रहे। "
    "आपके सभी सपने पूरे हों और आने वाला वर्ष आपके लिए नई उमंग, तरक्की और यादगार पलों से भरा हो।\n\n"
    "आपका दिन हँसी, प्यार और अपनों के साथ ढेर सारी खुशियाँ लेकर आए। "
    "जन्मदिन की बहुत-बहुत बधाई! 🌸"
)

DEFAULT_BIRTHDAY_TEMPLATE_EN = (
    "🎂 Dear {name} ji,\n\n"
    "Warmest birthday wishes to you from JSSG Unity Group! 🎉\n\n"
    "May God bless your life with immense joy, good health, peace, and great "
    "success. May all your dreams come true and the coming year be filled with "
    "new achievements, happiness, and cherished memories.\n\n"
    "Wishing you a very Happy Birthday! 🌸"
)

DEFAULT_ANNIVERSARY_TEMPLATE_HI = (
    "💐 प्रिय {names} जी,\n\n"
    "JSSG Unity Group की ओर से आपको और आपके जीवनसाथी को विवाह वर्षगांठ की "
    "हार्दिक शुभकामनाएँ! 💐\n\n"
    "आप दोनों का साथ प्रेम, विश्वास और आपसी समझ से हमेशा मजबूत बना रहे। "
    "ईश्वर आपके जीवन में सुख, शांति, समृद्धि और खुशियाँ बनाए रखे। "
    "आने वाले वर्ष आपके रिश्ते में और भी सुंदर यादें और खुशियाँ लेकर आएँ।\n\n"
    "आप दोनों को सुखद और मंगलमय विवाह वर्षगांठ की बहुत-बहुत बधाई! 🌸"
)

DEFAULT_ANNIVERSARY_TEMPLATE_EN = (
    "💐 Dear {names} ji,\n\n"
    "Heartiest wedding anniversary wishes to you and your spouse from "
    "JSSG Unity Group! 💐\n\n"
    "May your bond of love, trust, and mutual understanding grow stronger each day. "
    "May God bless your journey together with abundant happiness, peace, "
    "and prosperity.\n\n"
    "Wishing you both a very Happy Wedding Anniversary! 🌸"
)

DEFAULT_CELEBRATION_SETTINGS: dict[str, Any] = {
    "auto_wish_enabled": True,
    "auto_wish_time": "08:00",
    "send_via_whatsapp": True,
    "send_via_push_notification": False,
    "birthday_template_hi": DEFAULT_BIRTHDAY_TEMPLATE_HI,
    "birthday_template_en": DEFAULT_BIRTHDAY_TEMPLATE_EN,
    "anniversary_template_hi": DEFAULT_ANNIVERSARY_TEMPLATE_HI,
    "anniversary_template_en": DEFAULT_ANNIVERSARY_TEMPLATE_EN,
}

#: Relationship labels a spouse may be stored under (the form is inconsistent).
SPOUSE_ALIASES = ("spouse", "wife", "husband")

_MISSING_MARKERS = frozenset(
    {"na", "n/a", "n.a", "n.a.", "none", "null", "nil", "-", "--"}
)
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")

#: Everything ``ProfileService.build_profile`` reads, eager loaded so the async
#: session never attempts a lazy load while building a celebration card.
CELEBRATION_LOADS = (
    selectinload(Member.group),
    selectinload(Member.location),
    selectinload(Member.user),
    selectinload(Member.family_members),
    selectinload(Member.professional_info),
)

_CELEBRATION_CACHE_TTL = 120.0  # 2 minutes
_BIRTHDAY_CACHE: dict[tuple, tuple[float, list[BirthdayOut]]] = {}
_ANNIVERSARY_CACHE: dict[tuple, tuple[float, list[AnniversaryOut]]] = {}
_CELEBRATION_CACHE_LOCK = Lock()


def clear_celebration_cache() -> None:
    with _CELEBRATION_CACHE_LOCK:
        _BIRTHDAY_CACHE.clear()
        _ANNIVERSARY_CACHE.clear()


def clean_display_name(value: Any) -> str | None:
    """Return a clean human name or ``None`` if blank or a placeholder like ``NA``."""
    if value is None:
        return None
    cleaned = " ".join(str(value).split()).strip()
    if not cleaned or cleaned.casefold() in _MISSING_MARKERS:
        return None
    return cleaned


def clean_phone(value: Any) -> str | None:
    """Return a trimmed phone string or ``None`` for blank/placeholder values."""
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned or cleaned.casefold() in _MISSING_MARKERS:
        return None
    return cleaned


def render_wish_template(template: str, context: dict[str, Any]) -> str:
    """Safely substitute ``{placeholder}`` tokens without failing on unknown braces."""

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in context and context[key] is not None:
            return str(context[key])
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, template)


def resolve_birthday_recipient_names(
    *,
    occasion: str,
    member_name: str | None,
    spouse_name: str | None,
) -> tuple[str, str]:
    """Return ``(hindi_name, english_name)`` with graceful fallbacks when missing/NA."""
    m_clean = clean_display_name(member_name)
    s_clean = clean_display_name(spouse_name)
    if occasion == "spouse_birthday":
        return (s_clean or "जीवनसाथी", s_clean or "Member")
    return (m_clean or "सदस्य", m_clean or "Member")


def resolve_anniversary_couple_names(
    *,
    member_name: str | None,
    spouse_name: str | None,
) -> tuple[str, str]:
    """Return ``(hindi_names, english_names)`` with fallback when missing/NA."""
    m_clean = clean_display_name(member_name)
    s_clean = clean_display_name(spouse_name)
    if m_clean and s_clean:
        joined = f"{m_clean} & {s_clean}"
        return (joined, joined)
    if m_clean:
        return (m_clean, m_clean)
    if s_clean:
        return (s_clean, s_clean)
    return ("सदस्य", "Member")


def format_birthday_messages(
    cfg: CelebrationSettingsOut,
    *,
    occasion: str,
    member_name: str | None,
    spouse_name: str | None,
    group_name: str | None,
) -> tuple[str, str]:
    """Render ``(wish_message_hi, wish_message_en)`` for a birthday celebration."""
    m_clean = clean_display_name(member_name)
    s_clean = clean_display_name(spouse_name)
    grp_clean = clean_display_name(group_name) or DEFAULT_GROUP_NAME
    name_hi, name_en = resolve_birthday_recipient_names(
        occasion=occasion, member_name=m_clean, spouse_name=s_clean
    )
    ctx_hi = {
        "name": name_hi,
        "names": name_hi,
        "years": "",
        "group_name": grp_clean,
        "member_name": m_clean or "सदस्य",
        "spouse_name": s_clean or "जीवनसाथी",
    }
    ctx_en = {
        "name": name_en,
        "names": name_en,
        "years": "",
        "group_name": grp_clean,
        "member_name": m_clean or "Member",
        "spouse_name": s_clean or "Member",
    }
    return (
        render_wish_template(cfg.birthday_template_hi, ctx_hi),
        render_wish_template(cfg.birthday_template_en, ctx_en),
    )


def format_anniversary_messages(
    cfg: CelebrationSettingsOut,
    *,
    member_name: str | None,
    spouse_name: str | None,
    years: int | None,
    group_name: str | None,
) -> tuple[str, str]:
    """Render ``(wish_message_hi, wish_message_en)`` for an anniversary celebration."""
    m_clean = clean_display_name(member_name)
    s_clean = clean_display_name(spouse_name)
    grp_clean = clean_display_name(group_name) or DEFAULT_GROUP_NAME
    names_hi, names_en = resolve_anniversary_couple_names(
        member_name=m_clean, spouse_name=s_clean
    )
    years_str = str(years) if (years is not None and years > 0) else ""
    ctx_hi = {
        "name": m_clean or s_clean or "सदस्य",
        "names": names_hi,
        "years": years_str,
        "group_name": grp_clean,
        "member_name": m_clean or "सदस्य",
        "spouse_name": s_clean or "जीवनसाथी",
    }
    ctx_en = {
        "name": m_clean or s_clean or "Member",
        "names": names_en,
        "years": years_str,
        "group_name": grp_clean,
        "member_name": m_clean or "Member",
        "spouse_name": s_clean or "Member",
    }
    return (
        render_wish_template(cfg.anniversary_template_hi, ctx_hi),
        render_wish_template(cfg.anniversary_template_en, ctx_en),
    )


def _template_fingerprint(cfg: CelebrationSettingsOut) -> str:
    """Short hash of templates so cache keys invalidate immediately on template edit."""
    raw = json.dumps(
        [
            cfg.birthday_template_hi,
            cfg.birthday_template_en,
            cfg.anniversary_template_hi,
            cfg.anniversary_template_en,
        ],
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _parse_date(value: Any) -> date | None:
    """A date in any of the spellings the registration data arrives in."""
    return parse_any_date(value)


def _same_day(value: Any, target: date) -> bool:
    """Whether ``value`` falls on ``target``'s month/day.

    A Feb 29 birthday is matched on Feb 28 in a non-leap year, when that is the
    month's last day, so those members still surface in ordinary years.
    """
    if value is None:
        return False
    if isinstance(value, str):
        parsed = parse_any_date(value)
        if parsed is None:
            return False
        value = parsed
    elif isinstance(value, datetime):
        value = value.date()
    if not hasattr(value, "month") or not hasattr(value, "day"):
        return False
    if value.month == target.month and value.day == target.day:
        return True
    feb_29_on_28 = (
        target.month == 2 and target.day == 28 and value.month == 2 and value.day == 29
    )
    # Feb 29 exists only in leap years; only celebrate it early in a common year.
    try:
        date(target.year, 2, 29)
    except ValueError:
        return feb_29_on_28
    return False


def _date_text_patterns(target: date) -> list[str]:
    """Generate SQL ILIKE patterns for matching target month and day across date string formats."""
    pairs = [(target.day, target.month)]
    if target.month == 2 and target.day == 28:
        try:
            date(target.year, 2, 29)
        except ValueError:
            pairs.append((29, 2))

    patterns: set[str] = set()
    for d, m in pairs:
        # ISO format: YYYY-MM-DD
        patterns.add(f"%-{m:02d}-{d:02d}")
        patterns.add(f"%-{m:02d}-{d:02d}T%")
        patterns.add(f"%-{m:02d}-{d:02d} %")
        # Standard Indian format: DD/MM/YYYY, DD-MM-YYYY
        patterns.add(f"{d:02d}/{m:02d}/%")
        patterns.add(f"{d:02d}-{m:02d}-%")
        patterns.add(f"{d}/{m}/%")
        patterns.add(f"{d}-{m}-%")
        patterns.add(f"{d:02d}/{m}/%")
        patterns.add(f"{d:02d}-{m}-%")
        patterns.add(f"{d}/{m:02d}/%")
        patterns.add(f"{d}-{m:02d}-%")
        # US format: M/D/YYYY, MM/DD/YYYY
        patterns.add(f"{m}/{d}/%")
        patterns.add(f"{m:02d}/{d:02d}/%")
        patterns.add(f"{m}/{d:02d}/%")
        patterns.add(f"{m:02d}/{d}/%")

    return sorted(patterns)


def _date_col_match(col, target: date):
    """SQL condition to match a DATE column's month and day."""
    conds = [
        and_(
            func.extract("month", col) == target.month,
            func.extract("day", col) == target.day,
        )
    ]
    if target.month == 2 and target.day == 28:
        try:
            date(target.year, 2, 29)
        except ValueError:
            conds.append(
                and_(
                    func.extract("month", col) == 2,
                    func.extract("day", col) == 29,
                )
            )
    return or_(*conds) if len(conds) > 1 else conds[0]


class CelebrationService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.profiles = ProfileService(session)

    # ------------------------------------------------------------------
    # settings & templates
    # ------------------------------------------------------------------
    async def _ensure_app_settings_table(self) -> None:
        await self.session.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key VARCHAR(100) PRIMARY KEY,
                    value JSONB NOT NULL DEFAULT '{}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
        )

    async def get_settings(self) -> CelebrationSettingsOut:
        """Read celebration settings from ``app_settings``, falling back to defaults."""
        data: dict[str, Any] = dict(DEFAULT_CELEBRATION_SETTINGS)
        try:
            result = await self.session.execute(
                text("SELECT value FROM app_settings WHERE key = :k LIMIT 1"),
                {"k": CELEBRATION_SETTINGS_KEY},
            )
            row = result.scalar_one_or_none()
            if inspect.iscoroutine(row):
                row.close()
                row = None
            if isinstance(row, dict):
                data.update({k: v for k, v in row.items() if v is not None})
            elif isinstance(row, str):
                parsed = json.loads(row)
                if isinstance(parsed, dict):
                    data.update({k: v for k, v in parsed.items() if v is not None})
        except Exception:
            try:
                await self.session.rollback()
            except Exception:
                pass
        return CelebrationSettingsOut(**data)

    async def update_settings(
        self,
        data: CelebrationSettingsUpdate,
        *,
        user_id: UUID | None = None,
    ) -> CelebrationSettingsOut:
        """Persist celebration settings & templates and invalidate caches."""
        current = await self.get_settings()
        payload = current.model_dump()
        updates = data.model_dump(exclude_none=True)
        payload.update(updates)

        await self._ensure_app_settings_table()
        await self.session.execute(
            text(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (:k, CAST(:val AS jsonb), now())
                ON CONFLICT (key) DO UPDATE
                SET value = EXCLUDED.value, updated_at = now()
                """
            ),
            {
                "k": CELEBRATION_SETTINGS_KEY,
                "val": json.dumps(payload, ensure_ascii=False),
            },
        )
        await AuditService(self.session).log(
            AuditAction.CELEBRATION_SETTINGS_UPDATE,
            user_id=user_id,
            entity_type="app_settings",
            details=payload,
        )
        await self.session.flush()
        clear_celebration_cache()
        try:
            await redis_client.delete_pattern("cache:celebrations:*")
        except Exception:
            pass
        return CelebrationSettingsOut(**payload)

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------
    async def birthdays(self, scope: AccessScope, target: date) -> list[BirthdayOut]:
        cfg = await self.get_settings()
        tpl_hash = _template_fingerprint(cfg)
        cache_key = (
            target.isoformat(),
            scope.unrestricted,
            str(scope.group_id),
            str(scope.member_id),
            tpl_hash,
        )
        now = time.time()
        with _CELEBRATION_CACHE_LOCK:
            if cache_key in _BIRTHDAY_CACHE:
                cached_time, cached_items = _BIRTHDAY_CACHE[cache_key]
                if now - cached_time < _CELEBRATION_CACHE_TTL:
                    return list(cached_items)

        redis_key = (
            f"cache:celebrations:v2:birthdays:{target.isoformat()}:"
            f"{scope.unrestricted}:{scope.group_id or 'none'}:"
            f"{scope.member_id or 'none'}:{tpl_hash}"
        )
        cached_json = await redis_client.get_json(redis_key)
        if cached_json is not None:
            cached_list = [BirthdayOut.model_validate(item) for item in cached_json]
            with _CELEBRATION_CACHE_LOCK:
                _BIRTHDAY_CACHE[cache_key] = (now, cached_list)
            return cached_list

        members = await self._candidates(scope, self._birthday_candidates(target))
        items: list[BirthdayOut] = []
        for member in members:
            profile = self.profiles.build_profile(member)
            member_person = _member_person(member, profile)
            spouse_person = _spouse_person(member, profile)
            member_dob = parse_any_date(profile.member_dob) or member.date_of_birth
            common = _common_fields(member)
            group_name = common.get("group_name")
            if _same_day(member_dob, target):
                wish_hi, wish_en = format_birthday_messages(
                    cfg,
                    occasion="member_birthday",
                    member_name=member_person.full_name,
                    spouse_name=spouse_person.full_name if spouse_person else None,
                    group_name=group_name,
                )
                items.append(
                    BirthdayOut(
                        occasion="member_birthday",
                        date=target,
                        member=member_person,
                        spouse=spouse_person,
                        wish_message_hi=wish_hi,
                        wish_message_en=wish_en,
                        **common,
                    )
                )
            spouse_dob = parse_any_date(profile.spouse_dob)
            if spouse_dob is None and spouse_person is not None:
                spouse_dob = parse_any_date(spouse_person.date_of_birth)
            if spouse_dob is not None and _same_day(spouse_dob, target):
                wish_hi, wish_en = format_birthday_messages(
                    cfg,
                    occasion="spouse_birthday",
                    member_name=member_person.full_name,
                    spouse_name=spouse_person.full_name if spouse_person else None,
                    group_name=group_name,
                )
                items.append(
                    BirthdayOut(
                        occasion="spouse_birthday",
                        date=target,
                        member=member_person,
                        spouse=spouse_person,
                        wish_message_hi=wish_hi,
                        wish_message_en=wish_en,
                        **common,
                    )
                )
        with _CELEBRATION_CACHE_LOCK:
            _BIRTHDAY_CACHE[cache_key] = (now, items)
        try:
            await redis_client.set_json(
                redis_key,
                [item.model_dump(mode="json") for item in items],
                ttl=3600,
            )
        except Exception:
            pass
        return items

    async def anniversaries(
        self, scope: AccessScope, target: date
    ) -> list[AnniversaryOut]:
        cfg = await self.get_settings()
        tpl_hash = _template_fingerprint(cfg)
        cache_key = (
            target.isoformat(),
            scope.unrestricted,
            str(scope.group_id),
            str(scope.member_id),
            tpl_hash,
        )
        now = time.time()
        with _CELEBRATION_CACHE_LOCK:
            if cache_key in _ANNIVERSARY_CACHE:
                cached_time, cached_items = _ANNIVERSARY_CACHE[cache_key]
                if now - cached_time < _CELEBRATION_CACHE_TTL:
                    return list(cached_items)

        redis_key = (
            f"cache:celebrations:v2:anniversaries:{target.isoformat()}:"
            f"{scope.unrestricted}:{scope.group_id or 'none'}:"
            f"{scope.member_id or 'none'}:{tpl_hash}"
        )
        cached_json = await redis_client.get_json(redis_key)
        if cached_json is not None:
            cached_list = [AnniversaryOut.model_validate(item) for item in cached_json]
            with _CELEBRATION_CACHE_LOCK:
                _ANNIVERSARY_CACHE[cache_key] = (now, cached_list)
            return cached_list

        members = await self._candidates(scope, self._anniversary_candidates(target))
        items: list[AnniversaryOut] = []
        for member in members:
            profile = self.profiles.build_profile(member)
            anniversary = parse_any_date(profile.anniversary_date)
            if not _same_day(anniversary, target):
                continue
            years = (
                (target.year - anniversary.year)
                if (anniversary and anniversary.year)
                else None
            )
            member_person = _member_person(member, profile)
            spouse_person = _spouse_person(member, profile)
            common = _common_fields(member)
            wish_hi, wish_en = format_anniversary_messages(
                cfg,
                member_name=member_person.full_name,
                spouse_name=spouse_person.full_name if spouse_person else None,
                years=years,
                group_name=common.get("group_name"),
            )
            items.append(
                AnniversaryOut(
                    date=target,
                    years=years,
                    member=member_person,
                    spouse=spouse_person,
                    wish_message_hi=wish_hi,
                    wish_message_en=wish_en,
                    **common,
                )
            )
        with _CELEBRATION_CACHE_LOCK:
            _ANNIVERSARY_CACHE[cache_key] = (now, items)
        try:
            await redis_client.set_json(
                redis_key,
                [item.model_dump(mode="json") for item in items],
                ttl=3600,
            )
        except Exception:
            pass
        return items

    # ------------------------------------------------------------------
    # query building
    # ------------------------------------------------------------------
    async def _candidates(self, scope: AccessScope, has_dates) -> list[Member]:
        """Every scoped member that can possibly have a date to compare.

        The SQL pass only keeps members that carry some date at all; it can not
        compare the dates itself because ``profile_data`` mixes formats
        (``M/D/YYYY``, ``DD-MM-YYYY``, ISO) that a LIKE or a cast would read
        wrongly. The exact month/day test is done in Python against the fully
        built profile, which is the same value the member directory displays.
        """
        stmt = (
            select(Member)
            .options(*CELEBRATION_LOADS)
            .where(Member.is_deleted.is_(False), *_scope_conditions(scope), has_dates)
        )
        result = await self.session.execute(stmt.order_by(Member.first_name))
        return list(result.scalars().all())

    @staticmethod
    def _birthday_candidates(target: date | None = None):
        if target is None:
            return or_(
                Member.date_of_birth.isnot(None),
                Member.profile_data["member_dob"].astext.isnot(None),
                Member.profile_data["spouse_dob"].astext.isnot(None),
                Member.family_members.any(
                    and_(
                        FamilyMember.date_of_birth.isnot(None),
                        func.lower(func.trim(FamilyMember.relationship_type)).in_(
                            SPOUSE_ALIASES
                        ),
                    )
                ),
            )
        patterns = _date_text_patterns(target)
        m_dob_text = Member.profile_data["member_dob"].astext
        s_dob_text = Member.profile_data["spouse_dob"].astext
        text_conds = [m_dob_text.ilike(p) for p in patterns] + [
            s_dob_text.ilike(p) for p in patterns
        ]
        return or_(
            _date_col_match(Member.date_of_birth, target),
            *text_conds,
            Member.family_members.any(
                and_(
                    _date_col_match(FamilyMember.date_of_birth, target),
                    func.lower(func.trim(FamilyMember.relationship_type)).in_(
                        SPOUSE_ALIASES
                    ),
                )
            ),
        )

    @staticmethod
    def _anniversary_candidates(target: date | None = None):
        if target is None:
            return Member.profile_data["anniversary_date"].astext.isnot(None)
        patterns = _date_text_patterns(target)
        col = Member.profile_data["anniversary_date"].astext
        return or_(*(col.ilike(p) for p in patterns))


def _scope_conditions(scope: AccessScope) -> list:
    """Read scope, matching the member directory's rules.

    A SUPER_ADMIN sees everyone; a GROUP_ADMIN only their group; a MEMBER with
    no group only their own row.
    """
    if scope.unrestricted:
        return []
    if scope.group_id is not None:
        return [
            select(MemberGroupMembership.id)
            .where(
                MemberGroupMembership.member_id == Member.id,
                MemberGroupMembership.group_id == scope.group_id,
            )
            .exists()
        ]
    if scope.member_id is not None:
        return [Member.id == scope.member_id]
    return []


def _spouse_family_member(member: Member) -> FamilyMember | None:
    for item in sorted(
        member.family_members,
        key=lambda value: value.created_at.isoformat() if value.created_at else "",
    ):
        if item.relationship_type.strip().casefold() in SPOUSE_ALIASES:
            return item
    return None


def _member_person(member: Member, profile) -> CelebrationPersonOut:
    user = getattr(member, "user", None)
    phone = (
        clean_phone(getattr(profile, "phone_number", None))
        or clean_phone(member.contact_phone)
        or (clean_phone(user.phone_number) if user else None)
    )
    return CelebrationPersonOut(
        id=member.id,
        full_name=profile.full_name,
        photo_url=profile.member_photo_link or member.profile_photo_url,
        date_of_birth=_parse_date(profile.member_dob) or member.date_of_birth,
        phone_number=phone,
    )


def _spouse_person(member: Member, profile) -> CelebrationPersonOut | None:
    name = profile.spouse_name
    photo = profile.spouse_photo_link
    birthday = _parse_date(profile.spouse_dob)
    if not any((name, photo, birthday)):
        return None
    spouse = _spouse_family_member(member)
    phone = clean_phone(getattr(profile, "spouse_mobile", None)) or (
        clean_phone(spouse.contact_phone) if spouse else None
    )
    return CelebrationPersonOut(
        id=spouse.id if spouse else None,
        full_name=name,
        photo_url=photo,
        date_of_birth=birthday,
        phone_number=phone,
    )


def _common_fields(member: Member) -> dict[str, Any]:
    """Group and location of the member's card, ignoring soft-deleted rows."""
    group = member.group
    if group is not None and group.is_deleted:
        group = None
    location = member.location
    if location is not None and location.is_deleted:
        location = None
    return {
        "group_id": group.id if group else None,
        "group_name": group.name if group else None,
        "location": (
            CelebrationLocationOut.model_validate(location) if location else None
        ),
    }
