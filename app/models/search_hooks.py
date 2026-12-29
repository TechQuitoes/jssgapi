"""ORM event hooks & helpers to keep normalized, phonetic, and spouse search columns in sync."""

from __future__ import annotations

from typing import Iterable

from sqlalchemy import event, inspect, select, update
from sqlalchemy.orm import Session, attributes

from app.models.emergency_contact import EmergencyContact
from app.models.event import Event
from app.models.family import FamilyMember
from app.models.group import SocialGroup
from app.models.jain_tirth import JainTirth
from app.models.location import Location
from app.models.member import Member
from app.utils.search_normalize import (
    build_search_latin_text,
    compact_alnum,
    digits_only,
    text_phonetic_keys,
)

SPOUSE_RELATIONSHIP_KEYWORDS: tuple[str, ...] = (
    "spouse",
    "wife",
    "husband",
    "पत्नी",
    "पति",
)


def is_spouse_relationship(relationship_type: str | None) -> bool:
    if not relationship_type:
        return False
    lowered = relationship_type.strip().lower()
    return any(kw in lowered for kw in SPOUSE_RELATIONSHIP_KEYWORDS)


def _loaded_rel(target, attr_name: str):
    """Return loaded relationship value without triggering lazy SQL I/O."""
    state = inspect(target)
    if attr_name not in state.attrs:
        return None
    val = state.attrs[attr_name].loaded_value
    if val is attributes.NO_VALUE:
        return None
    return val


def _phone_variants(raw: str | None) -> list[str]:
    d = digits_only(raw)
    if not d:
        return []
    out = [d]
    if d.startswith("91") and len(d) > 10:
        out.append(d[2:])
    elif d.startswith("0") and len(d) > 10:
        out.append(d[1:])
    return list(dict.fromkeys(out))


def sync_member_search_fields(
    target: Member, *, family_members: Iterable[FamilyMember] | None = None
) -> None:
    prof = target.profile_data if isinstance(target.profile_data, dict) else {}

    loc = _loaded_rel(target, "location")
    grp = _loaded_rel(target, "group")

    latin_parts: list[str | None] = [
        target.first_name,
        target.middle_name,
        target.last_name,
        target.first_name_hi,
        target.middle_name_hi,
        target.last_name_hi,
        prof.get("full_name"),
        target.contact_email,
        target.membership_number,
        target.address_line,
        target.address_line_hi,
        target.occupation_summary,
        target.occupation_summary_hi,
        target.post_holder_title,
        prof.get("city"),
        prof.get("state"),
        prof.get("area"),
        prof.get("address"),
        prof.get("pincode"),
        prof.get("member_occupation"),
        prof.get("member_education"),
        prof.get("company_name"),
        prof.get("group_designation"),
        prof.get("social_group_name"),
        prof.get("social_group_association_name"),
    ]
    if loc is not None:
        latin_parts.extend([loc.name, loc.name_hi, loc.city, loc.area, loc.state])
    if grp is not None:
        latin_parts.extend([grp.name, grp.name_hi, grp.city, grp.state, grp.group_id])

    target.search_latin = build_search_latin_text(*latin_parts) or None

    phonetic_parts: list[str | None] = [
        target.first_name,
        target.middle_name,
        target.last_name,
        target.first_name_hi,
        target.middle_name_hi,
        target.last_name_hi,
        prof.get("full_name"),
        prof.get("city"),
        prof.get("social_group_name"),
        prof.get("social_group_association_name"),
    ]
    if loc is not None:
        phonetic_parts.extend([loc.name, loc.city])
    if grp is not None:
        phonetic_parts.extend([grp.name, grp.name_hi, grp.city])

    target.search_phonetic = text_phonetic_keys(*phonetic_parts) or None

    compact_parts = [
        compact_alnum(target.membership_number),
        compact_alnum(str(target.id)) if target.id else "",
    ]
    compact_joined = " ".join(p for p in compact_parts if p)
    target.search_compact_id = compact_joined[:128] if compact_joined else None

    phone_tokens: list[str] = []
    for raw_phone in (
        target.contact_phone,
        prof.get("phone"),
        prof.get("mobile_number"),
    ):
        phone_tokens.extend(_phone_variants(raw_phone))
    phone_joined = " ".join(dict.fromkeys(phone_tokens))
    target.search_phone_digits = phone_joined[:128] if phone_joined else None

    # Spouse fields: combine profile_data + loaded/provided family_members
    fams = family_members if family_members is not None else _loaded_rel(target, "family_members")
    sync_member_spouse_fields(target, family_members=fams)


def sync_member_spouse_fields(
    target: Member, *, family_members: Iterable[FamilyMember] | None = None
) -> None:
    prof = target.profile_data if isinstance(target.profile_data, dict) else {}
    spouse_names: list[str | None] = [
        prof.get("spouse_name"),
        prof.get("spouse_occupation"),
        prof.get("spouse_education"),
    ]
    spouse_phonetic_names: list[str | None] = [prof.get("spouse_name")]
    spouse_phones: list[str] = []
    spouse_phones.extend(_phone_variants(prof.get("spouse_mobile")))

    if family_members:
        for fm in family_members:
            if is_spouse_relationship(getattr(fm, "relationship_type", None)):
                spouse_names.extend([fm.name, fm.name_hi, fm.occupation, fm.occupation_hi])
                spouse_phonetic_names.extend([fm.name, fm.name_hi])
                spouse_phones.extend(_phone_variants(fm.contact_phone))

    target.search_spouse_latin = build_search_latin_text(*spouse_names) or None
    target.search_spouse_phonetic = text_phonetic_keys(*spouse_phonetic_names) or None
    phone_str = " ".join(dict.fromkeys(spouse_phones))
    target.search_spouse_phone = phone_str or None


def sync_group_search_fields(target: SocialGroup) -> None:
    loc = _loaded_rel(target, "location")
    latin_parts: list[str | None] = [
        target.name,
        target.name_hi,
        target.group_id,
        target.city,
        target.state,
        target.category,
        target.description,
        target.description_hi,
        target.address,
        target.contact_name,
        target.contact_name_hi,
    ]
    if loc is not None:
        latin_parts.extend([loc.name, loc.name_hi, loc.city, loc.area, loc.state])
    target.search_latin = build_search_latin_text(*latin_parts) or None
    target.search_phonetic = (
        text_phonetic_keys(
            target.name,
            target.name_hi,
            target.city,
            loc.name if loc is not None else None,
            loc.city if loc is not None else None,
        )
        or None
    )


def sync_tirth_search_fields(target: JainTirth) -> None:
    target.search_latin = (
        build_search_latin_text(
            target.title,
            target.location,
            target.city,
            target.state,
            target.description,
            target.contact_person_name_1,
            target.contact_person_name_2,
        )
        or None
    )
    target.search_phonetic = (
        text_phonetic_keys(
            target.title,
            target.location,
            target.city,
            target.state,
        )
        or None
    )


def sync_event_search_fields(target: Event) -> None:
    loc = _loaded_rel(target, "location")
    latin_parts: list[str | None] = [
        target.title,
        target.title_hi,
        target.description,
        target.description_hi,
        target.venue_name,
        target.venue_name_hi,
        target.venue_address,
        target.event_type,
        target.event_type_other,
        target.host_name,
    ]
    if loc is not None:
        latin_parts.extend([loc.name, loc.name_hi, loc.city, loc.area, loc.state])
    target.search_latin = build_search_latin_text(*latin_parts) or None
    target.search_phonetic = (
        text_phonetic_keys(
            target.title,
            target.title_hi,
            target.venue_name,
            target.venue_name_hi,
            loc.name if loc is not None else None,
            loc.city if loc is not None else None,
        )
        or None
    )


def sync_location_search_fields(target: Location) -> None:
    target.search_latin = (
        build_search_latin_text(
            target.name, target.name_hi, target.city, target.area, target.state, target.pincode
        )
        or None
    )
    target.search_phonetic = (
        text_phonetic_keys(target.name, target.name_hi, target.city, target.area) or None
    )


def sync_emergency_contact_search_fields(target: EmergencyContact) -> None:
    target.phone_digits = digits_only(target.phone_number)[:50] or None
    target.search_latin = (
        build_search_latin_text(
            target.title,
            target.title_hi,
            target.category,
            target.description,
            target.description_hi,
        )
        or None
    )


def _on_member_write(mapper, connection, target: Member) -> None:
    sync_member_search_fields(target)


def _on_group_write(mapper, connection, target: SocialGroup) -> None:
    sync_group_search_fields(target)


def _on_tirth_write(mapper, connection, target: JainTirth) -> None:
    sync_tirth_search_fields(target)


def _on_event_write(mapper, connection, target: Event) -> None:
    sync_event_search_fields(target)


def _on_location_write(mapper, connection, target: Location) -> None:
    sync_location_search_fields(target)


def _on_emergency_write(mapper, connection, target: EmergencyContact) -> None:
    sync_emergency_contact_search_fields(target)


def _on_after_flush(session: Session, flush_context) -> None:
    """Keep Member.search_spouse_* updated whenever FamilyMember rows are flushed."""
    affected_member_ids = set()
    for obj in session.new | session.dirty | session.deleted:
        if isinstance(obj, FamilyMember) and obj.member_id is not None:
            affected_member_ids.add(obj.member_id)

    if not affected_member_ids:
        return

    for mid in affected_member_ids:
        row = session.execute(
            select(Member.profile_data).where(Member.id == mid)
        ).first()
        if row is None:
            continue
        prof = row[0] if isinstance(row[0], dict) else {}
        fms = list(
            session.execute(
                select(FamilyMember).where(FamilyMember.member_id == mid)
            )
            .scalars()
            .all()
        )
        dummy = Member(id=mid, first_name="", last_name="", profile_data=prof)
        sync_member_spouse_fields(dummy, family_members=fms)
        session.execute(
            update(Member)
            .where(Member.id == mid)
            .values(
                search_spouse_latin=dummy.search_spouse_latin,
                search_spouse_phonetic=dummy.search_spouse_phonetic,
                search_spouse_phone=dummy.search_spouse_phone,
            )
        )


_HOOKS_REGISTERED = False


def register_search_hooks() -> None:
    global _HOOKS_REGISTERED
    if _HOOKS_REGISTERED:
        return
    for model, fn in (
        (Member, _on_member_write),
        (SocialGroup, _on_group_write),
        (JainTirth, _on_tirth_write),
        (Event, _on_event_write),
        (Location, _on_location_write),
        (EmergencyContact, _on_emergency_write),
    ):
        event.listen(model, "before_insert", fn)
        event.listen(model, "before_update", fn)
    event.listen(Session, "after_flush", _on_after_flush)
    _HOOKS_REGISTERED = True
