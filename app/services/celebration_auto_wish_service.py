"""Daily automatic birthday and wedding anniversary wish dispatcher."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import AuditAction
from app.core.scope import AccessScope
from app.integrations.whatsapp import send_celebration_whatsapp_wish
from app.models.celebration_wish_log import CelebrationWishLog
from app.models.member import Member
from app.models.notification import Notification
from app.models.user import User
from app.schemas.celebration import AnniversaryOut, BirthdayOut
from app.services.audit_service import AuditService
from app.services.celebration_service import (
    CelebrationService,
    resolve_anniversary_couple_names,
    resolve_birthday_recipient_names,
)
from app.services.notification_service import send_push_notification_to_user

logger = logging.getLogger(__name__)

IST_ZONE = ZoneInfo("Asia/Kolkata")


def ist_now() -> datetime:
    """Current wall-clock datetime in Indian Standard Time (IST)."""
    return datetime.now(IST_ZONE)


def _phone_variants(phone: str | None) -> list[str]:
    if not phone:
        return []
    cleaned = phone.strip().replace(" ", "").replace("-", "")
    if not cleaned:
        return []
    variants = {cleaned}
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    if len(digits) == 10 and digits[0] in "6789":
        variants.add(digits)
        variants.add(f"+91{digits}")
        variants.add(f"91{digits}")
    elif len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
        ten = digits[2:]
        variants.add(ten)
        variants.add(f"+91{ten}")
        variants.add(digits)
    return list(variants)


@dataclass
class AutoWishRunSummary:
    wish_date: str
    auto_wish_enabled: bool
    auto_wish_time: str
    send_via_whatsapp: bool
    send_via_push_notification: bool
    dry_run: bool = False
    skipped: bool = False
    skip_reason: str | None = None
    total_celebrations: int = 0
    processed: int = 0
    skipped_duplicate: int = 0
    push_sent_count: int = 0
    in_app_saved_count: int = 0
    whatsapp_sent_count: int = 0
    failed_count: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "wish_date": self.wish_date,
            "auto_wish_enabled": self.auto_wish_enabled,
            "auto_wish_time": self.auto_wish_time,
            "send_via_whatsapp": self.send_via_whatsapp,
            "send_via_push_notification": self.send_via_push_notification,
            "dry_run": self.dry_run,
            "skipped": self.skipped,
            "skip_reason": self.skip_reason,
            "total_celebrations": self.total_celebrations,
            "processed": self.processed,
            "skipped_duplicate": self.skipped_duplicate,
            "push_sent_count": self.push_sent_count,
            "in_app_saved_count": self.in_app_saved_count,
            "whatsapp_sent_count": self.whatsapp_sent_count,
            "failed_count": self.failed_count,
            "items": self.items,
        }


class CelebrationAutoWishService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.celebrations = CelebrationService(session)

    async def _ensure_wish_logs_table(self) -> None:
        await self.session.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS celebration_wish_logs (
                    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    member_id UUID NOT NULL REFERENCES members(id) ON DELETE CASCADE,
                    occasion VARCHAR(32) NOT NULL,
                    wish_date DATE NOT NULL,
                    recipient_user_id UUID REFERENCES users(id) ON DELETE SET NULL,
                    recipient_phone VARCHAR(30),
                    push_sent BOOLEAN NOT NULL DEFAULT false,
                    in_app_saved BOOLEAN NOT NULL DEFAULT false,
                    whatsapp_sent BOOLEAN NOT NULL DEFAULT false,
                    status VARCHAR(32) NOT NULL DEFAULT 'SENT',
                    error_details TEXT,
                    details JSONB,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    created_by UUID,
                    updated_by UUID,
                    CONSTRAINT uq_celebration_wish_logs_member_occasion_date
                        UNIQUE (member_id, occasion, wish_date)
                )
                """
            )
        )

    async def _load_existing_logs(self, wish_date: date) -> set[tuple[UUID, str]]:
        result = await self.session.execute(
            select(CelebrationWishLog.member_id, CelebrationWishLog.occasion).where(
                CelebrationWishLog.wish_date == wish_date
            )
        )
        return {(row[0], row[1]) for row in result.all()}

    async def _resolve_user_maps(
        self,
        member_ids: list[UUID],
        phones: list[str],
    ) -> tuple[dict[UUID, UUID], dict[str, UUID]]:
        """Map ``member_id -> active user_id`` and ``phone -> active user_id``."""
        member_user_map: dict[UUID, UUID] = {}
        phone_user_map: dict[str, UUID] = {}

        if member_ids:
            stmt_members = (
                select(Member.id, User.id)
                .join(User, Member.user_id == User.id)
                .where(
                    Member.id.in_(member_ids),
                    Member.is_deleted.is_(False),
                    User.is_active.is_(True),
                    User.deleted_at.is_(None),
                )
            )
            res_m = await self.session.execute(stmt_members)
            for mid, uid in res_m.all():
                if mid and uid:
                    member_user_map[mid] = uid

        phone_candidates: set[str] = set()
        for phone in phones:
            phone_candidates.update(_phone_variants(phone))

        if phone_candidates:
            stmt_users = select(User.id, User.phone_number).where(
                User.phone_number.in_(list(phone_candidates)),
                User.is_active.is_(True),
                User.deleted_at.is_(None),
            )
            res_u = await self.session.execute(stmt_users)
            for uid, phone_number in res_u.all():
                if uid and phone_number:
                    for variant in _phone_variants(phone_number):
                        phone_user_map.setdefault(variant, uid)

        return member_user_map, phone_user_map

    async def _claim_wish_slot(
        self,
        *,
        member_id: UUID,
        occasion: str,
        wish_date: date,
        recipient_user_id: UUID | None,
        recipient_phone: str | None,
    ) -> UUID | None:
        stmt = (
            pg_insert(CelebrationWishLog)
            .values(
                member_id=member_id,
                occasion=occasion,
                wish_date=wish_date,
                recipient_user_id=recipient_user_id,
                recipient_phone=recipient_phone,
                push_sent=False,
                in_app_saved=False,
                whatsapp_sent=False,
                status="PROCESSING",
            )
            .on_conflict_do_nothing(
                constraint="uq_celebration_wish_logs_member_occasion_date"
            )
            .returning(CelebrationWishLog.id)
        )
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def run(
        self,
        *,
        target_date: date | None = None,
        dry_run: bool = False,
        respect_schedule: bool = False,
        actor_user_id: UUID | None = None,
    ) -> AutoWishRunSummary:
        """Execute daily auto-wish notifications & WhatsApp dispatches."""
        now_ist = ist_now()
        wish_date = target_date or now_ist.date()
        cfg = await self.celebrations.get_settings()

        summary = AutoWishRunSummary(
            wish_date=wish_date.isoformat(),
            auto_wish_enabled=cfg.auto_wish_enabled,
            auto_wish_time=cfg.auto_wish_time,
            send_via_whatsapp=cfg.send_via_whatsapp,
            send_via_push_notification=cfg.send_via_push_notification,
            dry_run=dry_run,
        )

        if not cfg.auto_wish_enabled:
            summary.skipped = True
            summary.skip_reason = "auto_wish_enabled is false"
            logger.info("Celebration auto-wish skipped: auto_wish_enabled is false")
            return summary

        if respect_schedule:
            sched_parts = cfg.auto_wish_time.split(":")
            sched_hour, sched_min = int(sched_parts[0]), int(sched_parts[1])
            if (now_ist.hour, now_ist.minute) < (sched_hour, sched_min):
                summary.skipped = True
                summary.skip_reason = (
                    f"Current IST time {now_ist.strftime('%H:%M')} is before "
                    f"scheduled time {cfg.auto_wish_time}"
                )
                logger.info("Celebration auto-wish skipped: %s", summary.skip_reason)
                return summary

        if not cfg.send_via_push_notification and not cfg.send_via_whatsapp:
            summary.skipped = True
            summary.skip_reason = (
                "Both send_via_whatsapp and send_via_push_notification are disabled"
            )
            logger.info("Celebration auto-wish skipped: %s", summary.skip_reason)
            return summary

        scope = AccessScope(unrestricted=True, group_id=None, member_id=None)
        birthdays = await self.celebrations.birthdays(scope, wish_date)
        anniversaries = await self.celebrations.anniversaries(scope, wish_date)

        all_events: list[BirthdayOut | AnniversaryOut] = [*birthdays, *anniversaries]
        summary.total_celebrations = len(all_events)
        if not all_events:
            return summary

        await self._ensure_wish_logs_table()
        existing_logs = await self._load_existing_logs(wish_date)

        member_ids = [
            item.member.id for item in all_events if item.member.id is not None
        ]
        all_phones: list[str] = []
        for item in all_events:
            if item.member.phone_number:
                all_phones.append(item.member.phone_number)
            if item.spouse and item.spouse.phone_number:
                all_phones.append(item.spouse.phone_number)

        member_user_map, phone_user_map = await self._resolve_user_maps(
            member_ids, all_phones
        )

        for item in all_events:
            member_id = item.member.id
            if member_id is None:
                continue
            occasion = item.occasion
            if (member_id, occasion) in existing_logs:
                summary.skipped_duplicate += 1
                continue

            member_uid = member_user_map.get(member_id)
            if member_uid is None and item.member.phone_number:
                for variant in _phone_variants(item.member.phone_number):
                    if variant in phone_user_map:
                        member_uid = phone_user_map[variant]
                        break

            spouse_uid: UUID | None = None
            if item.spouse and item.spouse.phone_number:
                for variant in _phone_variants(item.spouse.phone_number):
                    if variant in phone_user_map:
                        spouse_uid = phone_user_map[variant]
                        break

            if occasion == "member_birthday":
                target_user_ids = [member_uid] if member_uid else []
                whatsapp_phones = (
                    [item.member.phone_number] if item.member.phone_number else []
                )
                _, wa_name_en = resolve_birthday_recipient_names(
                    occasion=occasion,
                    member_name=item.member.full_name,
                    spouse_name=item.spouse.full_name if item.spouse else None,
                )
                wa_name_hi, _ = resolve_birthday_recipient_names(
                    occasion=occasion,
                    member_name=item.member.full_name,
                    spouse_name=item.spouse.full_name if item.spouse else None,
                )
                notif_type = "BIRTHDAY"
                push_title = "🎂 जन्मदिन की हार्दिक शुभकामनाएँ!"
            elif occasion == "spouse_birthday":
                if spouse_uid:
                    target_user_ids = [spouse_uid]
                elif member_uid:
                    target_user_ids = [member_uid]
                else:
                    target_user_ids = []
                primary_phone = (
                    item.spouse.phone_number
                    if item.spouse and item.spouse.phone_number
                    else item.member.phone_number
                )
                whatsapp_phones = [primary_phone] if primary_phone else []
                wa_name_hi, wa_name_en = resolve_birthday_recipient_names(
                    occasion=occasion,
                    member_name=item.member.full_name,
                    spouse_name=item.spouse.full_name if item.spouse else None,
                )
                notif_type = "BIRTHDAY"
                push_title = "🎂 जन्मदिन की हार्दिक शुभकामनाएँ!"
            else:
                target_user_ids = list(
                    dict.fromkeys(
                        uid for uid in (member_uid, spouse_uid) if uid is not None
                    )
                )
                whatsapp_phones = list(
                    dict.fromkeys(
                        p
                        for p in (
                            item.member.phone_number,
                            item.spouse.phone_number if item.spouse else None,
                        )
                        if p
                    )
                )
                wa_name_hi, wa_name_en = resolve_anniversary_couple_names(
                    member_name=item.member.full_name,
                    spouse_name=item.spouse.full_name if item.spouse else None,
                )
                notif_type = "ANNIVERSARY"
                push_title = "💐 विवाह वर्षगांठ की हार्दिक शुभकामनाएँ!"

            primary_user_id = target_user_ids[0] if target_user_ids else None
            primary_phone = whatsapp_phones[0] if whatsapp_phones else None

            if dry_run:
                summary.processed += 1
                summary.items.append(
                    {
                        "member_id": str(member_id),
                        "occasion": occasion,
                        "recipient_user_ids": [str(u) for u in target_user_ids],
                        "whatsapp_phones": whatsapp_phones,
                        "wish_message_hi": item.wish_message_hi,
                        "status": "DRY_RUN",
                    }
                )
                continue

            log_id = await self._claim_wish_slot(
                member_id=member_id,
                occasion=occasion,
                wish_date=wish_date,
                recipient_user_id=primary_user_id,
                recipient_phone=primary_phone,
            )
            if log_id is None:
                summary.skipped_duplicate += 1
                continue

            existing_logs.add((member_id, occasion))
            in_app_saved = False
            push_sent = False
            whatsapp_sent = False
            errors: list[str] = []
            details: dict[str, Any] = {
                "recipient_user_ids": [str(u) for u in target_user_ids],
                "whatsapp_phones": whatsapp_phones,
            }

            if cfg.send_via_push_notification:
                if not target_user_ids:
                    details["push_status"] = "skipped_no_active_user"
                for uid in target_user_ids:
                    try:
                        notif = Notification(
                            recipient_id=uid,
                            title=push_title,
                            body=item.wish_message_hi,
                            data=json.dumps(
                                {
                                    "category": "celebration",
                                    "notification_type": notif_type,
                                    "occasion": occasion,
                                    "member_id": str(member_id),
                                    "wish_date": wish_date.isoformat(),
                                    "wish_message_hi": item.wish_message_hi,
                                    "wish_message_en": item.wish_message_en,
                                    "link": "/celebrations",
                                },
                                ensure_ascii=False,
                            ),
                            notification_type=notif_type,
                            entity_type="celebration",
                            entity_id=member_id,
                            sent_at=datetime.now(UTC),
                        )
                        self.session.add(notif)
                        await self.session.flush()
                        in_app_saved = True

                        delivered = await send_push_notification_to_user(
                            self.session,
                            uid,
                            title=push_title,
                            body=item.wish_message_hi,
                            data={
                                "category": "celebration",
                                "notification_type": notif_type,
                                "occasion": occasion,
                                "member_id": str(member_id),
                                "notification_id": str(notif.id),
                                "wish_date": wish_date.isoformat(),
                                "link": "/celebrations",
                            },
                        )
                        if delivered > 0:
                            push_sent = True
                    except Exception as exc:
                        logger.warning(
                            "Push/In-App celebration wish failed for user %s: %s",
                            uid,
                            exc,
                        )
                        errors.append(f"push({uid}): {exc}")

            if cfg.send_via_whatsapp:
                if not whatsapp_phones:
                    details["whatsapp_status"] = "skipped_no_phone"
                wa_recipient_name = wa_name_hi or wa_name_en
                wa_message_ids: list[str] = []
                for phone in whatsapp_phones:
                    wa_result = await send_celebration_whatsapp_wish(
                        phone_number=phone,
                        occasion=occasion,
                        recipient_name=wa_recipient_name,
                        formatted_message=item.wish_message_hi,
                    )
                    if wa_result.success:
                        whatsapp_sent = True
                        if wa_result.message_id:
                            wa_message_ids.append(wa_result.message_id)
                    elif wa_result.skipped:
                        details["whatsapp_status"] = wa_result.error or "skipped"
                    elif wa_result.error:
                        errors.append(f"whatsapp: {wa_result.error}")
                if wa_message_ids:
                    details["whatsapp_message_ids"] = wa_message_ids

            if in_app_saved:
                summary.in_app_saved_count += 1
            if push_sent:
                summary.push_sent_count += 1
            if whatsapp_sent:
                summary.whatsapp_sent_count += 1

            any_delivered = in_app_saved or push_sent or whatsapp_sent
            if any_delivered and not errors:
                log_status = "SENT"
            elif any_delivered and errors:
                log_status = "PARTIAL"
            elif errors:
                log_status = "FAILED"
                summary.failed_count += 1
            else:
                log_status = "SKIPPED"

            log_row = await self.session.get(CelebrationWishLog, log_id)
            if log_row is not None:
                log_row.push_sent = push_sent
                log_row.in_app_saved = in_app_saved
                log_row.whatsapp_sent = whatsapp_sent
                log_row.status = log_status
                log_row.error_details = "; ".join(errors) if errors else None
                log_row.details = details
                await self.session.flush()

            summary.processed += 1
            summary.items.append(
                {
                    "member_id": str(member_id),
                    "occasion": occasion,
                    "status": log_status,
                    "push_sent": push_sent,
                    "in_app_saved": in_app_saved,
                    "whatsapp_sent": whatsapp_sent,
                }
            )

        if not dry_run and actor_user_id is not None:
            await AuditService(self.session).log(
                AuditAction.CELEBRATION_AUTO_WISH_RUN,
                user_id=actor_user_id,
                entity_type="celebration_wish_logs",
                details={
                    "wish_date": summary.wish_date,
                    "processed": summary.processed,
                    "skipped_duplicate": summary.skipped_duplicate,
                    "push_sent_count": summary.push_sent_count,
                    "in_app_saved_count": summary.in_app_saved_count,
                    "whatsapp_sent_count": summary.whatsapp_sent_count,
                    "failed_count": summary.failed_count,
                },
            )

        await self.session.commit()
        return summary

    async def list_wish_logs(
        self,
        *,
        wish_date: date | None = None,
        occasion: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[CelebrationWishLog], int]:
        await self._ensure_wish_logs_table()
        filters = []
        if wish_date is not None:
            filters.append(CelebrationWishLog.wish_date == wish_date)
        if occasion:
            filters.append(CelebrationWishLog.occasion == occasion)

        count_stmt = select(func.count(CelebrationWishLog.id)).where(*filters)
        total = (await self.session.execute(count_stmt)).scalar() or 0

        stmt = (
            select(CelebrationWishLog)
            .where(*filters)
            .order_by(
                CelebrationWishLog.wish_date.desc(),
                CelebrationWishLog.created_at.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self.session.execute(stmt)).scalars().all())
        return rows, total


async def run_daily_celebration_wishes(
    session: AsyncSession,
    *,
    target_date: date | None = None,
    dry_run: bool = False,
    respect_schedule: bool = False,
    actor_user_id: UUID | None = None,
) -> dict[str, Any]:
    """Convenience entry point for scheduler/cron callers."""
    summary = await CelebrationAutoWishService(session).run(
        target_date=target_date,
        dry_run=dry_run,
        respect_schedule=respect_schedule,
        actor_user_id=actor_user_id,
    )
    return summary.to_dict()
