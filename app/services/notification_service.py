from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification import Notification

if TYPE_CHECKING:
    from app.models.user import User

logger = logging.getLogger(__name__)


def format_currency_inr(amount: Decimal | float | int) -> str:
    try:
        amt = float(amount)
        if amt.is_integer():
            return f"₹{int(amt):,}"
        return f"₹{amt:,.2f}"
    except Exception:
        return f"₹{amount}"


async def get_admin_user_ids(
    session: AsyncSession, group_id: UUID | None = None
) -> list[UUID]:
    """Fetch user IDs for all SUPER_ADMINs, plus GROUP_ADMINs of the given group."""
    try:
        from app.models.member import Member
        from app.models.member_group import GroupMember
        from app.models.user import Role, User

        admin_ids: set[UUID] = set()

        # 1. Platform-wide Super Admins (SUPER_ADMIN, ADMIN, FEDERATION_ADMIN)
        stmt_super = (
            select(User.id)
            .join(Role, User.role_id == Role.id)
            .where(
                func.upper(func.trim(Role.name)).in_(
                    ["SUPER_ADMIN", "ADMIN", "FEDERATION_ADMIN"]
                ),
                User.is_active.is_(True),
                User.deleted_at.is_(None),
            )
        )
        res_super = await session.execute(stmt_super)
        for uid in res_super.scalars().all():
            if uid:
                admin_ids.add(uid)

        # 2. Group Admins of the specified group
        if group_id:
            stmt_ga = (
                select(User.id)
                .join(Role, User.role_id == Role.id)
                .where(
                    func.upper(func.trim(Role.name)).in_(
                        ["GROUP_ADMIN", "REGIONAL_ADMIN"]
                    ),
                    User.group_id == group_id,
                    User.is_active.is_(True),
                    User.deleted_at.is_(None),
                )
            )
            res_ga = await session.execute(stmt_ga)
            for uid in res_ga.scalars().all():
                if uid:
                    admin_ids.add(uid)

            # Check GroupMember table for members with GROUP_ADMIN role
            stmt_gm = (
                select(GroupMember.user_id)
                .join(User, GroupMember.user_id == User.id)
                .where(
                    GroupMember.group_id == group_id,
                    func.upper(func.trim(GroupMember.role)) == "GROUP_ADMIN",
                    User.is_active.is_(True),
                    User.deleted_at.is_(None),
                )
            )
            res_gm = await session.execute(stmt_gm)
            for uid in res_gm.scalars().all():
                if uid:
                    admin_ids.add(uid)

            # Check Member table fallback for group admin
            stmt_m = (
                select(Member.user_id)
                .join(User, Member.user_id == User.id)
                .join(Role, User.role_id == Role.id)
                .where(
                    Member.group_id == group_id,
                    func.upper(func.trim(Role.name)).in_(
                        ["GROUP_ADMIN", "REGIONAL_ADMIN"]
                    ),
                    User.is_active.is_(True),
                    User.deleted_at.is_(None),
                )
            )
            res_m = await session.execute(stmt_m)
            for uid in res_m.scalars().all():
                if uid:
                    admin_ids.add(uid)

        return list(admin_ids)
    except Exception as exc:
        logger.error("Failed to query admin user IDs for group %s: %s", group_id, exc)
        return []


async def get_group_admin_group_ids(session: AsyncSession, user: User) -> list[UUID]:
    """Fetch all group IDs administered by the user (from user.group_id, GroupMember, and Member fallback)."""
    group_ids: set[UUID] = set()
    if user.group_id:
        group_ids.add(user.group_id)

    try:
        from app.models.member_group import GroupMember

        stmt_gm = select(GroupMember.group_id).where(
            GroupMember.user_id == user.id,
            func.upper(func.trim(GroupMember.role)) == "GROUP_ADMIN",
        )
        res_gm = await session.execute(stmt_gm)
        for gid in res_gm.scalars().all():
            if gid:
                group_ids.add(gid)
    except Exception as exc:
        logger.debug("Could not query GroupMember for user %s: %s", user.id, exc)

    if not group_ids:
        try:
            from app.models.member import Member

            stmt_m = select(Member.group_id).where(Member.user_id == user.id)
            res_m = await session.execute(stmt_m)
            gid = res_m.scalar_one_or_none()
            if gid:
                group_ids.add(gid)
            elif user.phone_number:
                stmt_phone = select(Member.group_id).where(
                    Member.contact_phone == user.phone_number,
                    Member.is_deleted.is_(False),
                )
                res_phone = await session.execute(stmt_phone)
                gid_phone = res_phone.scalars().first()
                if gid_phone:
                    group_ids.add(gid_phone)
        except Exception as exc:
            logger.debug("Could not query Member for user %s: %s", user.id, exc)

    return list(group_ids)


async def create_payment_notification(
    session: AsyncSession,
    *,
    category: str,  # "contribution" | "group_payment" | "ad_payment" | "payment"
    amount: Decimal | float,
    group_id: UUID | None = None,
    donor_name: str | None = None,
    group_name: str | None = None,
    purpose: str | None = None,
    receipt_no: str | None = None,
    transaction_id: str | None = None,
    order_id: str | None = None,
    recipient_id: UUID | None = None,
    payment_id: UUID | None = None,
    sent_at: datetime | None = None,
    link: str | None = None,
) -> Notification | None:
    """Create a payment or contribution in-app notification in the database:

    a) Payer / Member: Receives a personalized confirmation ("आपका ₹X का सहयोग सफलतापूर्वक प्राप्त हुआ, धन्यवाद!")
    b) Group Admins & Super Admins: Receive an admin alert ("₹X का नया सहयोग प्राप्त हुआ - {donor_name}")
    """
    try:
        amt_float = float(amount)
        amt_disp = int(amt_float) if amt_float.is_integer() else f"{amt_float:.2f}"
        amt_inr = f"₹{amt_disp}"

        # Resolve missing group_id or group_name from Member/SocialGroup if available
        if not group_id and recipient_id:
            try:
                from app.models.member import Member

                stmt_m = select(Member.group_id).where(Member.user_id == recipient_id)
                res_m = await session.execute(stmt_m)
                resolved_gid = res_m.scalar_one_or_none()
                if isinstance(resolved_gid, UUID):
                    group_id = resolved_gid
                elif isinstance(resolved_gid, str):
                    group_id = UUID(resolved_gid)
            except Exception:
                pass

        if group_id and not group_name:
            try:
                from app.models.group import SocialGroup

                stmt_g = select(SocialGroup.name).where(SocialGroup.id == group_id)
                res_g = await session.execute(stmt_g)
                resolved_gname = res_g.scalar_one_or_none()
                if isinstance(resolved_gname, str):
                    group_name = resolved_gname
            except Exception:
                pass

        # 1. Determine titles and bodies for both Member and Admins
        if category == "contribution":
            member_push_title = "सहयोग प्राप्त हुआ"
            member_push_body = f"आपका {amt_inr} का सहयोग सफलतापूर्वक प्राप्त हुआ, धन्यवाद!"

            d_name = donor_name or "एक सदस्य"
            grp_suffix = f" ({group_name})" if group_name else ""
            admin_push_title = "नया सहयोग प्राप्त हुआ"
            admin_push_body = f"{amt_inr} का नया सहयोग प्राप्त हुआ - {d_name}{grp_suffix}"

            notification_type = "CONTRIBUTION"
            default_link = "/admin/contributions"
        elif category == "group_payment":
            member_push_title = "वार्षिक शुल्क भुगतान प्राप्त हुआ"
            member_push_body = f"आपका {amt_inr} का वार्षिक शुल्क सफलतापूर्वक प्राप्त हुआ, धन्यवाद!"

            grp_str = f" ({group_name})" if group_name else ""
            payer_str = f" - {donor_name}" if donor_name else ""
            admin_push_title = "नया भुगतान प्राप्त हुआ"
            admin_push_body = f"{amt_inr} का नया भुगतान प्राप्त हुआ{payer_str}{grp_str}"

            notification_type = "GROUP_PAYMENT"
            default_link = "/admin/payments"
        elif category == "ad_payment":
            member_push_title = "विज्ञापन भुगतान प्राप्त हुआ"
            member_push_body = (
                f"आपका {amt_inr} का विज्ञापन भुगतान सफलतापूर्वक प्राप्त हुआ, धन्यवाद!"
            )

            ad_target = donor_name or purpose or "विज्ञापन"
            admin_push_title = "नया विज्ञापन भुगतान प्राप्त हुआ"
            admin_push_body = f"{amt_inr} का नया विज्ञापन भुगतान प्राप्त हुआ - {ad_target}"

            notification_type = "AD_PAYMENT"
            default_link = "/admin/advertisements"
        else:
            member_push_title = "भुगतान प्राप्त हुआ"
            member_push_body = f"आपका {amt_inr} का भुगतान सफलतापूर्वक प्राप्त हुआ, धन्यवाद!"

            admin_push_title = "नया भुगतान प्राप्त हुआ"
            admin_push_body = f"{amt_inr} का नया भुगतान प्राप्त हुआ"

            notification_type = "PAYMENT"
            default_link = "/admin/payments"

        meta = {
            "category": category,
            "amount": amt_float,
            "donor_name": donor_name,
            "group_name": group_name,
            "group_id": str(group_id) if group_id else None,
            "purpose": purpose,
            "receipt_no": receipt_no,
            "transaction_id": transaction_id,
            "order_id": order_id,
            "link": link or default_link,
        }

        # 2. Create DB notification for the Member (if recipient_id is present)
        member_notif: Notification | None = None
        if recipient_id:
            member_notif = Notification(
                recipient_id=recipient_id,
                title=member_push_title,
                body=member_push_body,
                data=json.dumps({**meta, "target": "member"}),
                notification_type=notification_type,
                entity_type="payment" if category != "contribution" else "contribution",
                entity_id=payment_id,
                sent_at=sent_at or datetime.now(UTC),
            )
            session.add(member_notif)

        # 3. Create DB notification for Admins (recipient_id=None so it appears in Admin panel)
        admin_notif = Notification(
            recipient_id=None,
            title=admin_push_title,
            body=admin_push_body,
            data=json.dumps({**meta, "target": "admin"}),
            notification_type=notification_type,
            entity_type="payment" if category != "contribution" else "contribution",
            entity_id=payment_id,
            sent_at=sent_at or datetime.now(UTC),
        )
        session.add(admin_notif)
        await session.flush()

        return member_notif or admin_notif
    except Exception as exc:
        logger.warning("Could not create payment notification: %s", exc)
        return None
