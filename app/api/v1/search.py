from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BeforeValidator

from app.api.v1.events import _effective_member_group_ids, _event_out
from app.api.v1.jain_tirths import _tirth_out
from app.api.v1.members import _member_list_item
from app.core.constants import (
    AdvertisementStatus,
    EventStatus,
    GroupObligationStatus,
    MemberStatus,
    PaymentStatus,
    RoleName,
    resolve_role_name,
)
from app.core.exceptions import BadRequestException, ForbiddenException
from app.core.permissions import Permission, check_permission
from app.core.responses import ok
from app.core.scope import get_access_scope
from app.dependencies import CurrentUser, DBSession
from app.repositories.advertisement_repository import AdvertisementRepository
from app.repositories.event_repository import EventRepository
from app.repositories.group_repository import GroupRepository
from app.repositories.jain_tirth_repository import JainTirthRepository
from app.repositories.member_repository import MemberRepository
from app.repositories.obligation_repository import GroupPaymentObligationRepository
from app.schemas.advertisement import AdvertisementOut
from app.schemas.group_payment import GroupObligationOut
from app.schemas.search import GroupSearchItemOut
from app.services.event_image_service import EventImageService
from app.services.jain_tirth_image_service import JainTirthImageService
from app.services.payment_service import PaymentService
from app.services.profile_service import ProfileService
from app.utils.helpers import sanitize_search_query

router = APIRouter(prefix="/search", tags=["Search"])

SEARCH_TYPE_ALIASES: dict[str, str] = {
    "all": "all",
    "member": "members",
    "members": "members",
    "group": "groups",
    "groups": "groups",
    "jain_tirth": "jain_tirths",
    "jain_tirths": "jain_tirths",
    "jain-tirth": "jain_tirths",
    "jain-tirths": "jain_tirths",
    "tirth": "jain_tirths",
    "tirths": "jain_tirths",
    "thirth": "jain_tirths",
    "jain_thirth": "jain_tirths",
    "event": "events",
    "events": "events",
    "activity": "events",
    "activities": "events",
    "events_activities": "events",
    "advertisement": "advertisements",
    "advertisements": "advertisements",
    "ad": "advertisements",
    "ads": "advertisements",
    "contribution": "contributions",
    "contributions": "contributions",
    "donation": "contributions",
    "donations": "contributions",
    "fee_payment": "fee_payments",
    "fee_payments": "fee_payments",
    "fee-payment": "fee_payments",
    "fee-payments": "fee_payments",
    "fee": "fee_payments",
    "fees": "fee_payments",
    "payment": "fee_payments",
    "payments": "fee_payments",
}

CanonicalSearchType = Literal[
    "all",
    "members",
    "groups",
    "jain_tirths",
    "events",
    "advertisements",
    "contributions",
    "fee_payments",
]


def _normalize_search_type(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    key = value.strip().lower().replace(" ", "_")
    return SEARCH_TYPE_ALIASES.get(key, value)


SearchTypeQuery = Annotated[
    CanonicalSearchType,
    BeforeValidator(_normalize_search_type),
    Query(
        description=(
            "Category to search: all, members, groups, jain_tirths (or tirth), "
            "events, advertisements, contributions, or fee_payments"
        )
    ),
]

_CATEGORY_STATUS_SETS: dict[str, frozenset[str]] = {
    "members": frozenset(s.value for s in MemberStatus),
    "groups": frozenset({"ACTIVE", "INACTIVE"}),
    "jain_tirths": frozenset(s.value for s in EventStatus),
    "events": frozenset(s.value for s in EventStatus),
    "advertisements": frozenset(s.value for s in AdvertisementStatus),
    "contributions": frozenset(s.value for s in PaymentStatus),
    "fee_payments": frozenset(s.value for s in GroupObligationStatus),
}
_ALL_KNOWN_STATUSES = frozenset().union(*_CATEGORY_STATUS_SETS.values())


def _status_for_category(
    category: str, status: str | None, search_type: str
) -> str | None:
    if not status:
        return None
    if search_type != "all":
        return status
    upper = status.strip().upper()
    if upper in _CATEGORY_STATUS_SETS.get(category, ()):
        return upper
    # Unknown status string (e.g. a custom value): apply as-is instead of silently dropping it.
    if upper not in _ALL_KNOWN_STATUSES:
        return status
    return None


def _pagination(page: int, page_size: int, total: int) -> dict[str, int]:
    return {
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": (total + page_size - 1) // page_size if total > 0 else 0,
    }


@router.get("")
async def search(
    db: DBSession,
    current_user: CurrentUser,
    q: str = Query(..., min_length=1, max_length=200),
    type: SearchTypeQuery = "all",
    group_id: UUID | None = Query(default=None),
    group_name: str | None = Query(default=None, max_length=100),
    location: str | None = Query(default=None, max_length=100),
    status: str | None = Query(default=None),
    billing_period: str | None = Query(default=None, max_length=20),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """Unified, ranked keyword search across all platform categories.

    Supports ``type=all`` or individual categories: ``members``, ``groups``,
    ``jain_tirths`` (aliases: ``tirth``, ``thirth``), ``events``,
    ``advertisements``, ``contributions``, and ``fee_payments``. Works from a
    single character (e.g. ``q=n``) as well as multi-word queries, matching
    person names, surnames, spouse names & phone numbers, cities, groups,
    tirths, events, ads, contributions, and fee records with exact/prefix-first
    ranking and role-based access scoping.
    """
    keyword = sanitize_search_query(q)
    if not keyword:
        raise BadRequestException("Search query is empty", "INVALID_QUERY")

    role = resolve_role_name(current_user.role.name) if current_user.role else None
    can_members = check_permission(current_user, Permission.MEMBER_READ)
    can_groups = check_permission(current_user, Permission.GROUP_READ)
    can_tirths = check_permission(current_user, Permission.JAIN_TIRTH_READ)
    can_events = check_permission(current_user, Permission.EVENT_READ)
    can_ads = check_permission(current_user, Permission.ADVERTISEMENT_READ)
    can_contributions = role is not None and role != RoleName.GUEST
    can_fee_payments = check_permission(current_user, Permission.FEE_READ) or check_permission(
        current_user, Permission.PAYMENT_READ
    )

    # Explicit category requests enforce permission strictly; ``all`` includes
    # every category the caller is permitted to read.
    if type == "members" and not can_members:
        raise ForbiddenException("Missing permission: member.read")
    if type == "groups" and not can_groups:
        raise ForbiddenException("Missing permission: group.read")
    if type == "jain_tirths" and not can_tirths:
        raise ForbiddenException("Missing permission: jain_tirth.read")
    if type == "events" and not can_events:
        raise ForbiddenException("Missing permission: event.read")
    if type == "advertisements" and not can_ads:
        raise ForbiddenException("Missing permission: advertisement.read")
    if type == "contributions" and not can_contributions:
        raise ForbiddenException("Contributions search is not available for guest accounts")
    if type == "fee_payments" and not can_fee_payments:
        raise ForbiddenException("Missing permission: fee.read")

    want_members = type == "members" or (type == "all" and can_members)
    want_groups = type == "groups" or (type == "all" and can_groups)
    want_tirths = type == "jain_tirths" or (type == "all" and can_tirths)
    want_events = type == "events" or (type == "all" and can_events)
    want_ads = type == "advertisements" or (type == "all" and can_ads)
    want_contributions = type == "contributions" or (type == "all" and can_contributions)
    want_fee_payments = type == "fee_payments" or (type == "all" and can_fee_payments)

    scope = await get_access_scope(db, current_user)
    group_name = (group_name or "").strip() or None
    location = (location or "").strip() or None
    status = (status or "").strip() or None
    billing_period = (billing_period or "").strip() or None
    offset = (page - 1) * page_size

    # A caller-supplied group_id may only narrow the result, never widen it.
    if group_id is not None and not scope.unrestricted and group_id != scope.group_id:
        raise ForbiddenException("Operation is limited to your own group")
    if group_id is not None:
        effective_group = group_id
    elif scope.unrestricted:
        effective_group = None
    else:
        effective_group = scope.group_id

    data: dict[str, Any] = {}

    if want_members:
        member_id_filter = (
            scope.member_id
            if (not scope.unrestricted and scope.group_id is None)
            else None
        )
        members, total = await MemberRepository(db).search_detailed(
            keyword,
            group_id=effective_group,
            membership_status=_status_for_category("members", status, type),
            group_name=group_name,
            location=location,
            member_id=member_id_filter,
            limit=page_size,
            offset=offset,
        )
        profiles = ProfileService(db)
        data["members"] = {
            "items": [_member_list_item(m, profiles) for m in members],
            "pagination": _pagination(page, page_size, total),
        }

    if want_groups:
        groups_blocked = not scope.unrestricted and scope.group_id is None
        visible_group = effective_group if scope.unrestricted else scope.group_id
        if groups_blocked:
            data["groups"] = {
                "items": [],
                "pagination": _pagination(page, page_size, 0),
            }
        else:
            rows, total = await GroupRepository(db).search_detailed(
                keyword,
                group_id=visible_group,
                status=_status_for_category("groups", status, type),
                location=location,
                limit=page_size,
                offset=offset,
            )
            items = []
            for group, location_name, member_count in rows:
                item = GroupSearchItemOut.model_validate(group)
                item.location_name = location_name
                item.member_count = member_count
                items.append(item)
            data["groups"] = {
                "items": items,
                "pagination": _pagination(page, page_size, total),
            }

    if want_tirths:
        tirth_items, total = await JainTirthRepository(db).search_detailed(
            keyword,
            group_id=effective_group,
            public_only=(not scope.unrestricted and role != RoleName.GROUP_ADMIN),
            status=_status_for_category("jain_tirths", status, type),
            location=location,
            limit=page_size,
            offset=offset,
        )
        tirth_counts = await JainTirthImageService(db).batch_count_images(tirth_items)
        data["jain_tirths"] = {
            "items": [_tirth_out(t, tirth_counts.get(t.id, 0)) for t in tirth_items],
            "pagination": _pagination(page, page_size, total),
        }

    if want_events:
        if scope.unrestricted:
            ev_group_ids = {effective_group} if effective_group is not None else None
            ev_include_ungrouped = effective_group is None
            ev_public_only = False
        elif role is RoleName.GROUP_ADMIN:
            ev_group_ids = {scope.group_id} if scope.group_id is not None else set()
            ev_include_ungrouped = group_id is None
            ev_public_only = False
        else:
            ev_group_ids = await _effective_member_group_ids(
                db, scope.group_id, scope.member_id, current_user
            )
            if group_id is not None:
                ev_group_ids = {group_id}
                ev_include_ungrouped = False
            else:
                ev_include_ungrouped = True
            ev_public_only = True

        event_items, total = await EventRepository(db).search_detailed(
            keyword,
            group_ids=ev_group_ids,
            include_ungrouped=ev_include_ungrouped,
            public_only=ev_public_only,
            status=_status_for_category("events", status, type),
            location=location,
            limit=page_size,
            offset=offset,
        )
        event_counts = await EventImageService(db).batch_count_images(event_items)
        data["events"] = {
            "items": [_event_out(e, event_counts.get(e.id, 0)) for e in event_items],
            "pagination": _pagination(page, page_size, total),
        }

    if want_ads:
        is_admin = scope.unrestricted or role is RoleName.GROUP_ADMIN
        ad_items, total = await AdvertisementRepository(db).search_detailed(
            keyword,
            group_id=group_id if is_admin else effective_group,
            status=_status_for_category("advertisements", status, type),
            location=location,
            active_approved_only=not is_admin,
            advertiser_id=current_user.id if not is_admin else None,
            limit=page_size,
            offset=offset,
        )
        data["advertisements"] = {
            "items": [AdvertisementOut.model_validate(ad) for ad in ad_items],
            "pagination": _pagination(page, page_size, total),
        }

    if want_contributions:
        contrib_items, contrib_pag = await PaymentService(db).list_contributions(
            user=current_user,
            group_id=effective_group,
            search=keyword,
            location=location,
            status=_status_for_category("contributions", status, type),
            page=page,
            page_size=page_size,
        )
        data["contributions"] = {
            "items": contrib_items,
            "pagination": contrib_pag,
        }

    if want_fee_payments:
        ob_items, total = await GroupPaymentObligationRepository(db).search_detailed(
            keyword,
            group_id=effective_group,
            billing_period=billing_period,
            status=_status_for_category("fee_payments", status, type),
            location=location,
            limit=page_size,
            offset=offset,
        )
        fee_items = []
        for ob in ob_items:
            exp = float(ob.expected_amount)
            col = float(ob.collected_amount)
            out = GroupObligationOut.model_validate(ob)
            out.collection_percentage = round((col / exp) * 100, 1) if exp > 0 else 0.0
            if not out.due_date:
                out.due_date = "2027-03-31"
            fee_items.append(out.model_dump(by_alias=True))
        data["fee_payments"] = {
            "items": fee_items,
            "pagination": _pagination(page, page_size, total),
        }

    payload = ok("Search completed successfully", data)
    payload["query"] = {
        "q": keyword,
        "type": type,
        "group_id": str(group_id) if group_id is not None else None,
        "group_name": group_name,
        "location": location,
        "status": status,
        "billing_period": billing_period,
    }
    payload["summary"] = {
        "total_results": sum(
            section["pagination"]["total"] for section in data.values()
        ),
        "counts": {
            name: section["pagination"]["total"] for name, section in data.items()
        },
    }
    return payload
