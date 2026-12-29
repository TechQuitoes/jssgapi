from __future__ import annotations

from uuid import UUID

from sqlalchemy import String, and_, case, cast, false, func, or_, select
from sqlalchemy.orm import aliased, selectinload

from app.core.constants import LEGACY_ROLE_ALIASES, RoleName
from app.models.family import FamilyMember
from app.models.group import SocialGroup
from app.models.location import Location
from app.models.member import Member
from app.models.member_group import MemberGroupMembership
from app.models.professional import ProfessionalInformation
from app.models.search_hooks import SPOUSE_RELATIONSHIP_KEYWORDS, is_spouse_relationship
from app.models.user import Role, User
from app.repositories.base_repository import BaseRepository
from app.repositories.search_utils import (
    combine_token_search,
    compact_id_condition,
    contains_variants,
    exact_variants,
    ilike_contains,
    ilike_prefix,
    like_patterns,
    phone_match_conditions,
    phone_prefix_conditions,
    phonetic_match_condition,
    prefix_variants,
    word_start_variants,
)
from app.utils.helpers import is_valid_uuid
from app.utils.search_normalize import (
    build_search_latin_text,
    contains_devanagari,
    digits_only,
    is_phone_token,
    phonetic_key,
    query_token_phonetic,
    query_token_variants,
    split_words,
    tokenize_search_query,
)

# ``Member.group`` and ``Member.location`` use the default lazy strategy, which
# cannot be resolved inside an async session. Any query whose caller needs the
# profile fields (social_group_name, city, area) must eager load them.
MEMBER_PROFILE_LOADS = (
    selectinload(Member.group),
    selectinload(Member.group_memberships).selectinload(
        MemberGroupMembership.group
    ),
    selectinload(Member.location),
)

#: The roles whose holders are trustees of the group their member row belongs to.
TRUSTEE_ROLES = frozenset({RoleName.SUPER_ADMIN, RoleName.GROUP_ADMIN})

#: Every stored role label that resolves to a trustee role, including the
#: retired aliases that old imports may still carry. Matching the raw labels in
#: SQL keeps the filter working even when a row predates the role cleanup.
_TRUSTEE_ROLE_LABELS_BY_ROLE: dict[RoleName, frozenset[str]] = {
    role: frozenset(
        {role.value}
        | {
            label
            for label, resolved in LEGACY_ROLE_ALIASES.items()
            if resolved is role
        }
    )
    for role in TRUSTEE_ROLES
}
TRUSTEE_ROLE_LABELS = frozenset(
    label for labels in _TRUSTEE_ROLE_LABELS_BY_ROLE.values() for label in labels
)

#: Exact group designations that make a member a post holder even without a
#: ``GROUP_ADMIN``/``SUPER_ADMIN`` login role. Comparisons are case-insensitive
#: and trim surrounding whitespace, so an imported ``CHAIRMAN`` matches too.
#: Common punctuation aliases are listed so ``Vice-President`` and
#: ``Chairman and Managing Director`` are treated as the same office.
POST_HOLDER_DESIGNATIONS = frozenset(
    {
        "president",
        "vice president",
        "vice-president",
        "chairman",
        "chairman & managing director",
        "chairman and managing director",
        "protector",
        "secretary",
        "treasurer",
        "publicity secretary",
        "secretary treasurer",
        "secretary/treasurer",
    }
)

#: Titles that represent an admin login role rather than an independent office.
#: A member carrying one of these is only a post holder while their linked user
#: account still carries ``GROUP_ADMIN`` or ``SUPER_ADMIN``.
ADMIN_POST_HOLDER_TITLES = frozenset(
    {
        "group admin",
        "group_admin",
        "groupadmin",
        "admin",
        "super admin",
        "super_admin",
        "superadmin",
    }
)


def normalize_designation_key(value: str | None) -> str:
    """Fold a designation or title to single-spaced trimmed lowercase text."""
    return " ".join((value or "").strip().lower().split())


def is_admin_designation(value: str | None) -> bool:
    """True when ``value`` is an admin-role label like ``Group Admin`` or ``GROUP_ADMIN``."""
    key = normalize_designation_key(value)
    return bool(key and key in ADMIN_POST_HOLDER_TITLES)


def is_recognised_post_holder_designation(value: str | None) -> bool:
    """True when ``value`` is one of :data:`POST_HOLDER_DESIGNATIONS`."""
    key = normalize_designation_key(value)
    return bool(key and key in POST_HOLDER_DESIGNATIONS)


def _normalized_designation(column):
    """A designation column folded to trimmed, single-spaced lowercase text."""
    return func.lower(
        func.regexp_replace(func.btrim(column, _TRIM_CHARS), r"\s+", " ", "g")
    )


def post_holder_designation_filter():
    """Members whose group designation is one of the post-holder offices.

    The designation lives in ``members.profile_data`` and is mirrored into
    ``professional_information.designation``; either store may hold it. Exact
    matching keeps unrelated job titles such as ``Company Secretary`` or
    ``Past President`` out of the post-holder listing.
    """
    stored = _normalized_designation(
        Member.profile_data["group_designation"].astext
    )
    mirrored = (
        select(ProfessionalInformation.member_id)
        .where(
            ProfessionalInformation.member_id == Member.id,
            _normalized_designation(ProfessionalInformation.designation).in_(
                POST_HOLDER_DESIGNATIONS
            ),
        )
        .exists()
    )
    return or_(stored.in_(POST_HOLDER_DESIGNATIONS), mirrored)


def _is_primary_group_member(group_id):
    """True when ``group_id`` is the member's primary group.

    Secondary memberships in ``member_group_memberships`` (``priority > 1``)
    are normal group memberships and never promote a member's primary-group
    role or designation into a post on that secondary group.
    """
    primary_mgm = aliased(MemberGroupMembership)
    return or_(
        Member.group_id == group_id,
        and_(
            Member.group_id.is_(None),
            select(primary_mgm.id)
            .where(
                primary_mgm.member_id == Member.id,
                primary_mgm.group_id == group_id,
                primary_mgm.priority == 1,
            )
            .exists(),
        ),
    )


def _user_role_exists(labels: frozenset[str], *extra_conditions):
    return (
        select(User.id)
        .join(Role, Role.id == User.role_id)
        .where(
            User.id == Member.user_id,
            User.is_deleted.is_(False),
            func.upper(func.btrim(Role.name, _TRIM_CHARS)).in_(labels),
            *extra_conditions,
        )
        .exists()
    )


def trustee_role_filter(role: RoleName | None = None, group_id=None):
    """Members who are post holders of their group.

    With no explicit role, a member qualifies when their account carries
    ``GROUP_ADMIN`` or ``SUPER_ADMIN`` **or** their group designation is one of
    :data:`POST_HOLDER_DESIGNATIONS`. Passing a role narrows the result to that
    administrator role only, so a designation-only post holder is not returned.

    When ``group_id`` is supplied (either a UUID literal or a SQL column), the
    check is scoped to that specific group: ``GROUP_ADMIN`` matches only when
    ``User.group_id`` (falling back to the primary group when ``User.group_id``
    is null) equals ``group_id``, while ``SUPER_ADMIN`` and office designations
    apply only to the member's primary group.
    """
    if group_id is None:
        labels = (
            _TRUSTEE_ROLE_LABELS_BY_ROLE[role]
            if role is not None
            else TRUSTEE_ROLE_LABELS
        )
        role_condition = _user_role_exists(labels)
        if role is not None:
            return role_condition
        return or_(role_condition, post_holder_designation_filter())

    primary_match = _is_primary_group_member(group_id)
    group_admin_labels = _TRUSTEE_ROLE_LABELS_BY_ROLE[RoleName.GROUP_ADMIN]
    group_admin_condition = or_(
        _user_role_exists(group_admin_labels, User.group_id == group_id),
        and_(
            primary_match,
            _user_role_exists(group_admin_labels, User.group_id.is_(None)),
        ),
    )
    if role is RoleName.GROUP_ADMIN:
        return group_admin_condition

    super_admin_condition = and_(
        primary_match,
        _user_role_exists(_TRUSTEE_ROLE_LABELS_BY_ROLE[RoleName.SUPER_ADMIN]),
    )
    if role is RoleName.SUPER_ADMIN:
        return super_admin_condition

    return or_(
        group_admin_condition,
        super_admin_condition,
        and_(primary_match, post_holder_designation_filter()),
    )


def post_holder_filter(role: RoleName | None = None, group_id=None):
    """Canonical SQL filter for post holders across trustee, group, and dashboard queries.

    When ``role`` is provided, restricts to users holding that administrator role.
    Otherwise matches members who qualify via ``trustee_role_filter()`` OR carry a
    non-admin ``post_holder_title`` with ``is_post_holder = True``. Admin-only titles
    such as ``Group Admin`` never qualify a member whose user role is no longer an
    administrator.

    When ``group_id`` is provided, secondary memberships where the user is only a
    normal member are excluded so a post holder of Group A is not counted as a
    post holder of Group B.
    """
    if role is not None:
        return trustee_role_filter(role, group_id=group_id)

    non_admin_post_holder = and_(
        Member.is_post_holder.is_(True),
        func.btrim(func.coalesce(Member.post_holder_title, ""), _TRIM_CHARS) != "",
        ~_normalized_designation(
            func.coalesce(Member.post_holder_title, "")
        ).in_(ADMIN_POST_HOLDER_TITLES),
    )
    if group_id is not None:
        non_admin_post_holder = and_(
            _is_primary_group_member(group_id),
            non_admin_post_holder,
        )
    return or_(non_admin_post_holder, trustee_role_filter(group_id=group_id))


def member_group_filter(group_id):
    """Members linked to a group through any membership, not just the primary.

    The stale ``members.group_id`` pointer is also accepted so a row that
    predates the backfill is never hidden while the migration catches up.
    """
    linked = select(MemberGroupMembership.id).where(
        MemberGroupMembership.member_id == Member.id,
        MemberGroupMembership.group_id == group_id,
    ).exists()
    return or_(Member.group_id == group_id, linked)


def member_groups_filter(group_ids: set[UUID]):
    """Members linked to ANY of ``group_ids`` (primary or secondary membership)."""
    if not group_ids:
        return Member.id.is_(None)
    linked = (
        select(MemberGroupMembership.id)
        .where(
            MemberGroupMembership.member_id == Member.id,
            MemberGroupMembership.group_id.in_(group_ids),
        )
        .exists()
    )
    return or_(Member.group_id.in_(group_ids), linked)


def spouse_relationship_filter():
    """Match FamilyMember rows representing a spouse (EN & HI)."""
    rel_lower = func.lower(func.coalesce(FamilyMember.relationship_type, ""))
    return or_(*(rel_lower.contains(kw) for kw in SPOUSE_RELATIONSHIP_KEYWORDS))


def group_name_filter(group_name: str):
    """Case-insensitive match of a member's social group by name.

    A member's group name lives in one of two places: the free-text
    ``social_group_name`` kept in ``members.profile_data`` (sheet imports and
    members never linked to a group), or the linked ``social_groups`` row when
    ``group_id`` is set. Either may match, so the filter can never hide a member
    whose name is stored on the other side.
    """
    needle = group_name.strip().casefold()
    profile_name = func.lower(
        func.trim(Member.profile_data["social_group_name"].astext)
    )
    sg_linked = aliased(SocialGroup)
    linked_group = (
        select(MemberGroupMembership.id)
        .join(sg_linked, sg_linked.id == MemberGroupMembership.group_id)
        .where(
            MemberGroupMembership.member_id == Member.id,
            sg_linked.is_deleted.is_(False),
            func.lower(func.trim(sg_linked.name)) == needle,
        )
        .exists()
    )
    sg_legacy = aliased(SocialGroup)
    legacy_linked = (
        select(sg_legacy.id)
        .where(
            sg_legacy.id == Member.group_id,
            sg_legacy.is_deleted.is_(False),
            func.lower(func.trim(sg_legacy.name)) == needle,
        )
        .exists()
    )
    unlinked_profile_match = and_(
        Member.group_id.is_(None),
        ~select(MemberGroupMembership.id)
        .where(MemberGroupMembership.member_id == Member.id)
        .exists(),
        profile_name == needle,
    )
    return or_(unlinked_profile_match, linked_group, legacy_linked)


#: The characters trimmed off a stored designation. ``btrim`` only strips
#: spaces by default, so the whitespace a sheet import may leave behind is
#: listed explicitly.
_TRIM_CHARS = " \t\n\r"


def designation_filter(designation: str | None = None):
    """Members that carry a group designation, optionally a specific one.

    The designation is kept in ``members.profile_data`` and mirrored into
    ``professional_information.designation``; either store may hold it, so both
    are read. A blank value (``null``, ``""`` or whitespace only) means the
    member has no designation. Being a post holder is decided by the linked
    account's role or by an exact post-holder designation (see
    :func:`trustee_role_filter`); this filter only narrows by a designation.
    """
    stored = func.btrim(Member.profile_data["group_designation"].astext, _TRIM_CHARS)
    mirrored = (
        select(ProfessionalInformation.member_id)
        .where(
            ProfessionalInformation.member_id == Member.id,
            func.btrim(ProfessionalInformation.designation, _TRIM_CHARS) != "",
        )
        .exists()
    )
    condition = or_(stored != "", mirrored)
    needle = (designation or "").strip()
    if not needle:
        return condition
    # The designation is free text, so the match is case-insensitive and the
    # padded stored value is trimmed on both sides before comparing.
    return and_(
        condition,
        or_(
            func.lower(stored) == needle.casefold(),
            Member.id.in_(
                select(ProfessionalInformation.member_id).where(
                    func.lower(
                        func.btrim(ProfessionalInformation.designation, _TRIM_CHARS)
                    )
                    == needle.casefold()
                )
            ),
        ),
    )


def _member_term_conditions(term: str):
    """Build all field-matching SQL conditions for a single search term on Member."""
    _, prefix, contains, _ = like_patterns(term)

    full_name_first_last = func.concat(
        Member.first_name, " ", func.coalesce(Member.last_name, "")
    )
    full_name_with_middle = func.concat(
        Member.first_name,
        " ",
        func.coalesce(Member.middle_name, ""),
        " ",
        func.coalesce(Member.last_name, ""),
    )
    full_name_last_first = func.concat(
        Member.last_name, " ", func.coalesce(Member.first_name, "")
    )

    spouse_name_exists = (
        select(FamilyMember.id)
        .where(
            FamilyMember.member_id == Member.id,
            spouse_relationship_filter(),
            or_(
                contains_variants(FamilyMember.name, term),
                contains_variants(FamilyMember.name_hi, term),
                contains_variants(FamilyMember.occupation, term),
                contains_variants(FamilyMember.occupation_hi, term),
            ),
        )
        .exists()
    )
    fam_phone_conds = phone_match_conditions(FamilyMember.contact_phone, term, min_digits=3)
    spouse_phone_exists = (
        select(FamilyMember.id)
        .where(
            FamilyMember.member_id == Member.id,
            spouse_relationship_filter(),
            or_(*fam_phone_conds),
        )
        .exists()
        if fam_phone_conds
        else false()
    )
    sg_sec = aliased(SocialGroup)
    secondary_group_exists = (
        select(MemberGroupMembership.id)
        .join(sg_sec, sg_sec.id == MemberGroupMembership.group_id)
        .where(
            MemberGroupMembership.member_id == Member.id,
            sg_sec.is_deleted.is_(False),
            or_(
                contains_variants(sg_sec.name, term),
                contains_variants(sg_sec.name_hi, term),
                ilike_contains(sg_sec.group_id, contains),
                contains_variants(sg_sec.city, term),
                contains_variants(sg_sec.state, term),
                contains_variants(sg_sec.search_latin, term),
            ),
        )
        .exists()
    )

    conditions = [
        # Names & Hindi names (script-invariant via variants + search_latin)
        contains_variants(Member.first_name, term),
        contains_variants(Member.middle_name, term),
        contains_variants(Member.last_name, term),
        contains_variants(Member.first_name_hi, term),
        contains_variants(Member.middle_name_hi, term),
        contains_variants(Member.last_name_hi, term),
        contains_variants(full_name_first_last, term),
        contains_variants(full_name_with_middle, term),
        contains_variants(full_name_last_first, term),
        contains_variants(Member.profile_data["full_name"].astext, term),
        contains_variants(Member.search_latin, term),
        # Contact & membership
        ilike_contains(Member.contact_email, contains),
        *phone_match_conditions(Member.contact_phone, term, min_digits=3),
        *phone_match_conditions(Member.profile_data["phone"].astext, term, min_digits=3),
        *phone_match_conditions(Member.profile_data["mobile_number"].astext, term, min_digits=3),
        *phone_match_conditions(Member.search_phone_digits, term, min_digits=3),
        ilike_contains(Member.membership_number, contains),
        contains_variants(Member.address_line, term),
        contains_variants(Member.address_line_hi, term),
        contains_variants(Member.occupation_summary, term),
        contains_variants(Member.occupation_summary_hi, term),
        contains_variants(Member.post_holder_title, term),
        # Spouse fields (profile_data + family_members + precomputed)
        contains_variants(Member.profile_data["spouse_name"].astext, term),
        contains_variants(Member.profile_data["spouse_occupation"].astext, term),
        contains_variants(Member.profile_data["spouse_education"].astext, term),
        contains_variants(Member.search_spouse_latin, term),
        *phone_match_conditions(Member.profile_data["spouse_mobile"].astext, term, min_digits=3),
        *phone_match_conditions(Member.search_spouse_phone, term, min_digits=3),
        spouse_name_exists,
        spouse_phone_exists,
        # Location fields (City, State, Area, Pincode, Address)
        contains_variants(Location.name, term),
        contains_variants(Location.name_hi, term),
        contains_variants(Location.city, term),
        contains_variants(Location.state, term),
        contains_variants(Location.area, term),
        ilike_contains(Location.pincode, contains),
        contains_variants(Location.search_latin, term),
        contains_variants(Member.profile_data["city"].astext, term),
        contains_variants(Member.profile_data["state"].astext, term),
        contains_variants(Member.profile_data["area"].astext, term),
        contains_variants(Member.profile_data["address"].astext, term),
        ilike_contains(Member.profile_data["pincode"].astext, contains),
        # Social Group (primary, secondary memberships, and free-text sheet group)
        contains_variants(SocialGroup.name, term),
        contains_variants(SocialGroup.name_hi, term),
        ilike_contains(SocialGroup.group_id, contains),
        contains_variants(SocialGroup.city, term),
        contains_variants(SocialGroup.state, term),
        contains_variants(SocialGroup.search_latin, term),
        secondary_group_exists,
        contains_variants(Member.profile_data["social_group_name"].astext, term),
        contains_variants(
            Member.profile_data["social_group_association_name"].astext, term
        ),
        # Occupation / Education / Designation
        contains_variants(Member.profile_data["member_occupation"].astext, term),
        contains_variants(Member.profile_data["member_education"].astext, term),
        contains_variants(Member.profile_data["company_name"].astext, term),
        contains_variants(Member.profile_data["group_designation"].astext, term),
        # Member ID & Group ID prefix
        ilike_prefix(cast(Member.id, String), prefix),
        ilike_prefix(cast(Member.group_id, String), prefix),
    ]

    compact_cond = compact_id_condition(
        Member.membership_number, term, precomputed_col=Member.search_compact_id, min_len=2
    )
    if compact_cond is not None:
        conditions.append(compact_cond)

    # Phonetic fallback (only when token.length >= 3 and phonetic_key.length >= 2)
    for ph_col in (
        Member.search_phonetic,
        Member.search_spouse_phonetic,
        Location.search_phonetic,
        SocialGroup.search_phonetic,
    ):
        ph_cond = phonetic_match_condition(ph_col, term)
        if ph_cond is not None:
            conditions.append(ph_cond)

    ph_secondary = phonetic_match_condition(sg_sec.search_phonetic, term)
    if ph_secondary is not None:
        conditions.append(
            select(MemberGroupMembership.id)
            .join(sg_sec, sg_sec.id == MemberGroupMembership.group_id)
            .where(
                MemberGroupMembership.member_id == Member.id,
                sg_sec.is_deleted.is_(False),
                ph_secondary,
            )
            .exists()
        )

    if is_valid_uuid(term):
        parsed_uuid = UUID(term)
        conditions.extend([Member.id == parsed_uuid, Member.group_id == parsed_uuid])

    return or_(*conditions)


def _member_token_score(term: str):
    """Score a single token against the 15 Member priority tiers (higher = better)."""
    _, prefix, contains, _ = like_patterns(term)

    full_name_first_last = func.concat(
        Member.first_name, " ", func.coalesce(Member.last_name, "")
    )
    spouse_prefix_exists = (
        select(FamilyMember.id)
        .where(
            FamilyMember.member_id == Member.id,
            spouse_relationship_filter(),
            or_(
                prefix_variants(FamilyMember.name, term),
                prefix_variants(FamilyMember.name_hi, term),
            ),
        )
        .exists()
    )
    spouse_word_exists = (
        select(FamilyMember.id)
        .where(
            FamilyMember.member_id == Member.id,
            spouse_relationship_filter(),
            or_(
                word_start_variants(FamilyMember.name, term),
                word_start_variants(FamilyMember.name_hi, term),
            ),
        )
        .exists()
    )
    spouse_sub_exists = (
        select(FamilyMember.id)
        .where(
            FamilyMember.member_id == Member.id,
            spouse_relationship_filter(),
            or_(
                contains_variants(FamilyMember.name, term),
                contains_variants(FamilyMember.name_hi, term),
            ),
        )
        .exists()
    )
    spouse_phone_conds = phone_match_conditions(
        Member.profile_data["spouse_mobile"].astext, term, min_digits=3
    ) + phone_match_conditions(Member.search_spouse_phone, term, min_digits=3)
    fam_phone_conds = phone_match_conditions(FamilyMember.contact_phone, term, min_digits=3)
    spouse_phone_exists = (
        select(FamilyMember.id)
        .where(
            FamilyMember.member_id == Member.id,
            spouse_relationship_filter(),
            or_(*fam_phone_conds),
        )
        .exists()
        if fam_phone_conds
        else false()
    )
    compact_cond = compact_id_condition(
        Member.membership_number, term, precomputed_col=Member.search_compact_id, min_len=2
    )
    member_phone_conds = (
        phone_match_conditions(Member.contact_phone, term, min_digits=3)
        + phone_match_conditions(Member.profile_data["phone"].astext, term, min_digits=3)
        + phone_match_conditions(Member.profile_data["mobile_number"].astext, term, min_digits=3)
        + phone_match_conditions(Member.search_phone_digits, term, min_digits=3)
    )
    shorter_first = 40 - func.least(func.length(func.coalesce(Member.first_name, "")), 40)
    shorter_last = 40 - func.least(func.length(func.coalesce(Member.last_name, "")), 40)

    tier_cases = [
        # 1. First name prefix (+ exact + shorter bonus)
        (
            or_(
                exact_variants(Member.first_name, term),
                exact_variants(Member.first_name_hi, term),
            ),
            16000 + shorter_first,
        ),
        (
            or_(
                prefix_variants(Member.first_name, term),
                prefix_variants(Member.first_name_hi, term),
            ),
            15000 + shorter_first,
        ),
        # 2. Last name / surname prefix (+ exact + shorter bonus)
        (
            or_(
                exact_variants(Member.last_name, term),
                exact_variants(Member.last_name_hi, term),
            ),
            14800 + shorter_last,
        ),
        (
            or_(
                prefix_variants(Member.last_name, term),
                prefix_variants(Member.last_name_hi, term),
            ),
            14000 + shorter_last,
        ),
        # 3. Middle name prefix
        (
            or_(
                prefix_variants(Member.middle_name, term),
                prefix_variants(Member.middle_name_hi, term),
            ),
            13000,
        ),
        # 5. City, location, area prefix -> word-start
        (
            or_(
                prefix_variants(Location.city, term),
                prefix_variants(Location.name, term),
                prefix_variants(Location.area, term),
                prefix_variants(Member.profile_data["city"].astext, term),
                prefix_variants(Member.profile_data["area"].astext, term),
            ),
            11000,
        ),
        (
            or_(
                word_start_variants(Location.name, term),
                word_start_variants(Location.city, term),
                word_start_variants(Location.area, term),
                word_start_variants(Member.profile_data["city"].astext, term),
                word_start_variants(Member.profile_data["area"].astext, term),
                word_start_variants(Member.address_line, term),
                word_start_variants(Member.profile_data["address"].astext, term),
            ),
            10500,
        ),
        # 6. Group name prefix -> word-start
        (
            or_(
                prefix_variants(SocialGroup.name, term),
                prefix_variants(SocialGroup.name_hi, term),
                ilike_prefix(SocialGroup.group_id, prefix),
                prefix_variants(Member.profile_data["social_group_name"].astext, term),
            ),
            10000,
        ),
        (
            or_(
                word_start_variants(SocialGroup.name, term),
                word_start_variants(SocialGroup.name_hi, term),
                word_start_variants(Member.profile_data["social_group_name"].astext, term),
            ),
            9500,
        ),
        # 7. membership_number / id prefix -> substring -> compact alnum
        (ilike_prefix(Member.membership_number, prefix), 9000),
        (ilike_prefix(cast(Member.id, String), prefix), 9000),
        (ilike_contains(Member.membership_number, contains), 8700),
    ]
    if compact_cond is not None:
        tier_cases.append((compact_cond, 8500))
    # 8. Phone digits match (len >= 3)
    if member_phone_conds:
        tier_cases.append((or_(*member_phone_conds), 8000))
    # 9. Resolved spouse name prefix -> word-start -> spouse mobile digits
    tier_cases.extend(
        [
            (
                or_(
                    prefix_variants(Member.profile_data["spouse_name"].astext, term),
                    spouse_prefix_exists,
                ),
                7600,
            ),
            (
                or_(
                    word_start_variants(Member.profile_data["spouse_name"].astext, term),
                    spouse_word_exists,
                    word_start_variants(Member.search_spouse_latin, term),
                ),
                7300,
            ),
        ]
    )
    if spouse_phone_conds and spouse_phone_exists is not None:
        tier_cases.append((or_(*spouse_phone_conds, spouse_phone_exists), 7000))
    elif spouse_phone_conds:
        tier_cases.append((or_(*spouse_phone_conds), 7000))
    elif spouse_phone_exists is not None:
        tier_cases.append((spouse_phone_exists, 7000))

    tier_cases.extend(
        [
            # 10. full_name substring (and Latinized Hindi names)
            (
                or_(
                    contains_variants(Member.first_name, term),
                    contains_variants(Member.last_name, term),
                    contains_variants(full_name_first_last, term),
                    contains_variants(Member.profile_data["full_name"].astext, term),
                    contains_variants(Member.first_name_hi, term),
                    contains_variants(Member.last_name_hi, term),
                ),
                6500,
            ),
            # 11. Resolved spouse name substring
            (
                or_(
                    contains_variants(Member.profile_data["spouse_name"].astext, term),
                    spouse_sub_exists,
                    contains_variants(Member.search_spouse_latin, term),
                ),
                6000,
            ),
            # 12. city, location, area, address substring
            (
                or_(
                    contains_variants(Location.city, term),
                    contains_variants(Location.name, term),
                    contains_variants(Location.area, term),
                    contains_variants(Location.state, term),
                    contains_variants(Member.profile_data["city"].astext, term),
                    contains_variants(Member.profile_data["area"].astext, term),
                    contains_variants(Member.address_line, term),
                    contains_variants(Member.profile_data["address"].astext, term),
                ),
                5500,
            ),
            # 13. group_name substring
            (
                or_(
                    contains_variants(SocialGroup.name, term),
                    contains_variants(SocialGroup.name_hi, term),
                    contains_variants(Member.profile_data["social_group_name"].astext, term),
                ),
                5000,
            ),
            # 14. designation / occupation / email / spouse_occupation / spouse_education
            (
                or_(
                    prefix_variants(Member.post_holder_title, term),
                    prefix_variants(Member.profile_data["group_designation"].astext, term),
                    prefix_variants(Member.occupation_summary, term),
                    prefix_variants(Member.profile_data["member_occupation"].astext, term),
                ),
                4500,
            ),
            (
                or_(
                    contains_variants(Member.post_holder_title, term),
                    contains_variants(Member.profile_data["group_designation"].astext, term),
                    contains_variants(Member.occupation_summary, term),
                    contains_variants(Member.profile_data["member_occupation"].astext, term),
                    ilike_contains(Member.contact_email, contains),
                ),
                4200,
            ),
            (
                or_(
                    contains_variants(Member.profile_data["spouse_occupation"].astext, term),
                    contains_variants(Member.profile_data["spouse_education"].astext, term),
                    contains_variants(Member.search_latin, term),
                ),
                4000,
            ),
        ]
    )

    # 15. Phonetic fallback (only token len >= 3, phonetic len >= 2)
    ph_conds = [
        c
        for c in (
            phonetic_match_condition(Member.search_phonetic, term),
            phonetic_match_condition(Member.search_spouse_phonetic, term),
            phonetic_match_condition(Location.search_phonetic, term),
            phonetic_match_condition(SocialGroup.search_phonetic, term),
        )
        if c is not None
    ]
    if ph_conds:
        tier_cases.append((or_(*ph_conds), 2000))

    return case(*tier_cases, else_=100)


def _build_member_search_expressions(query: str):
    tokens = tokenize_search_query(query)
    if not tokens:
        return None, None
    clean_q = " ".join(tokens)

    single_needle_match = _member_term_conditions(clean_q)
    where_condition = combine_token_search(
        single_needle_match, tokens, _member_term_conditions
    )

    full_name_first_last = func.concat(
        Member.first_name, " ", func.coalesce(Member.last_name, "")
    )
    score_expr = sum((_member_token_score(t) for t in tokens[:6]), 0)

    # Tier 4 bonus: both first_name and last_name match across multi-word tokens
    if len(tokens) >= 2:
        first_any = or_(
            *(
                or_(
                    contains_variants(Member.first_name, t),
                    contains_variants(Member.first_name_hi, t),
                )
                for t in tokens[:6]
            )
        )
        last_any = or_(
            *(
                or_(
                    contains_variants(Member.last_name, t),
                    contains_variants(Member.last_name_hi, t),
                )
                for t in tokens[:6]
            )
        )
        score_expr = score_expr + case((and_(first_any, last_any), 3000), else_=0)

    # Full-phrase exact/prefix boost
    score_expr = score_expr + case(
        (exact_variants(full_name_first_last, clean_q), 4000),
        (exact_variants(Member.profile_data["full_name"].astext, clean_q), 4000),
        (prefix_variants(full_name_first_last, clean_q), 2000),
        else_=0,
    )

    return where_condition, score_expr


def find_matched_spouse_name(member: Member, query: str | None) -> str | None:
    """Return the matched spouse name if ``query`` matched spouse name or spouse mobile."""
    tokens = tokenize_search_query(query)
    if not tokens:
        return None

    prof = member.profile_data if isinstance(member.profile_data, dict) else {}
    spouses: list[tuple[str, str]] = []
    direct_name = (prof.get("spouse_name") or "").strip()
    direct_phone = digits_only(prof.get("spouse_mobile"))
    if direct_name or direct_phone:
        spouses.append((direct_name, direct_phone))

    for fm in getattr(member, "family_members", None) or ():
        if is_spouse_relationship(getattr(fm, "relationship_type", None)):
            fname = (fm.name or fm.name_hi or "").strip()
            fphone = digits_only(fm.contact_phone)
            if fname or fphone:
                spouses.append((fname, fphone))

    if not spouses:
        return None

    for sp_name, sp_phone in spouses:
        name_latin = build_search_latin_text(sp_name)
        name_words = split_words(sp_name) + split_words(name_latin)
        name_phonetics = {
            phonetic_key(w) for w in name_words if len(phonetic_key(w)) >= 2
        }

        for tok in tokens:
            matched_tok = False
            tok_lower = tok.lower()
            # Name match (direct, transliterated, or phonetic)
            if sp_name:
                for variant in query_token_variants(tok):
                    v_low = variant.lower()
                    if v_low in sp_name.lower() or v_low in name_latin:
                        matched_tok = True
                        break
                if not matched_tok:
                    qp = query_token_phonetic(tok)
                    if qp and qp in name_phonetics:
                        matched_tok = True
            # Phone digits match ONLY when token is purely phone-like (len >= 3)
            if not matched_tok and sp_phone and is_phone_token(tok):
                d = digits_only(tok)
                if len(d) >= 3:
                    if d in sp_phone or (d.startswith("91") and len(d) > 10 and d[2:] in sp_phone):
                        matched_tok = True
            if matched_tok:
                return sp_name or None
    return None


class MemberRepository(BaseRepository[Member]):
    model = Member

    def apply_filters(self, stmt, filters: dict[str, object]):
        for key, value in filters.items():
            if value is None:
                continue
            if key == "group_id":
                stmt = stmt.where(member_group_filter(value))
            else:
                stmt = stmt.where(getattr(Member, key) == value)
        return stmt

    async def get_by_id(self, instance_id) -> Member | None:
        """Fetch a member that is not soft-deleted.

        ``DELETE /api/v1/members/{id}`` only flips ``is_deleted``, so a lookup
        that ignores the flag would keep serving a member that was deleted,
        and every write endpoint would still accept it.
        """
        result = await self.session.execute(
            select(Member).where(Member.id == instance_id, Member.is_deleted.is_(False))
        )
        return result.scalar_one_or_none()

    async def get_by_user_id(self, user_id) -> Member | None:
        result = await self.session.execute(
            select(Member).where(
                Member.user_id == user_id,
                Member.is_deleted.is_(False),
            )
        )
        return result.scalar_one_or_none()

    async def get_by_membership_number(self, number: str) -> Member | None:
        result = await self.session.execute(
            select(Member).where(
                Member.membership_number == number,
                Member.is_deleted.is_(False),
            )
        )
        return result.scalar_one_or_none()

    async def get_by_phone(self, phone: str) -> Member | None:
        normalized = phone.strip()
        local = normalized.removeprefix("+91")
        conditions = [Member.contact_phone == normalized]
        if local != normalized:
            conditions.append(Member.contact_phone == local)
        result = await self.session.execute(
            select(Member).where(
                Member.is_deleted.is_(False),
                or_(*conditions),
            )
        )
        return result.scalars().first()

    @staticmethod
    def _phone_candidates(phone: str) -> list[str]:
        raw = phone.strip().replace(" ", "").replace("-", "")
        local = raw.removeprefix("+91")
        if local.startswith("0") and len(local) > 10:
            local = local[1:]
        if len(local) == 10 and local.isdigit():
            with_prefix = f"+91{local}"
            return list({raw, local, with_prefix})
        return list({raw, local})

    async def get_by_spouse_phone(self, phone: str) -> Member | None:
        candidates = self._phone_candidates(phone)
        spouse_rel_types = ["spouse", "wife", "husband"]
        spouse_phone_match = (
            select(FamilyMember.id)
            .where(
                FamilyMember.member_id == Member.id,
                func.lower(FamilyMember.relationship_type).in_(spouse_rel_types),
                func.trim(FamilyMember.contact_phone).in_(candidates),
            )
            .exists()
        )

        conditions = [
            func.trim(Member.profile_data["spouse_mobile"].astext).in_(candidates),
            spouse_phone_match,
        ]

        stmt = select(Member).where(
            Member.is_deleted.is_(False),
            or_(*conditions),
        )
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def check_phone_in_use(
        self,
        phone: str,
        *,
        exclude_member_id: UUID | None = None,
        exclude_user_id: UUID | None = None,
    ) -> tuple[bool, str | None]:
        """Check if a phone number exists as a member mobile or spouse mobile in DB.

        Returns (True, "member_phone") if matched on user or member primary phone,
        (True, "spouse_phone") if matched on member or family spouse phone,
        or (False, None) if not present.
        """
        candidates = self._phone_candidates(phone)

        # 1. Check users table
        user_stmt = select(User.id).where(
            User.is_deleted.is_(False),
            func.trim(User.phone_number).in_(candidates),
        )
        if exclude_user_id is not None:
            user_stmt = user_stmt.where(User.id != exclude_user_id)
        user_res = (await self.session.execute(user_stmt)).scalars().first()
        if user_res is not None:
            return True, "member_phone"

        # 2. Check members table primary mobile
        member_conditions = [
            func.trim(Member.contact_phone).in_(candidates),
            func.trim(Member.profile_data["phone"].astext).in_(candidates),
            func.trim(Member.profile_data["mobile_number"].astext).in_(candidates),
        ]
        member_stmt = select(Member.id).where(
            Member.is_deleted.is_(False),
            or_(*member_conditions),
        )
        if exclude_member_id is not None:
            member_stmt = member_stmt.where(Member.id != exclude_member_id)
        if exclude_user_id is not None:
            member_stmt = member_stmt.where(
                or_(Member.user_id != exclude_user_id, Member.user_id.is_(None))
            )
        member_res = (await self.session.execute(member_stmt)).scalars().first()
        if member_res is not None:
            return True, "member_phone"

        # 3. Check spouse mobile in members.profile_data or family_members
        spouse_rel_types = ["spouse", "wife", "husband"]
        spouse_fam_match = (
            select(FamilyMember.id)
            .where(
                FamilyMember.member_id == Member.id,
                func.lower(FamilyMember.relationship_type).in_(spouse_rel_types),
                func.trim(FamilyMember.contact_phone).in_(candidates),
            )
            .exists()
        )
        spouse_conditions = [
            func.trim(Member.profile_data["spouse_mobile"].astext).in_(candidates),
            spouse_fam_match,
        ]
        spouse_stmt = select(Member.id).where(
            Member.is_deleted.is_(False),
            or_(*spouse_conditions),
        )
        if exclude_member_id is not None:
            spouse_stmt = spouse_stmt.where(Member.id != exclude_member_id)
        if exclude_user_id is not None:
            spouse_stmt = spouse_stmt.where(
                or_(Member.user_id != exclude_user_id, Member.user_id.is_(None))
            )
        spouse_res = (await self.session.execute(spouse_stmt)).scalars().first()
        if spouse_res is not None:
            return True, "spouse_phone"

        return False, None

    async def list_by_group(
        self, group_id, limit: int = 100, offset: int = 0
    ) -> list[Member]:
        result = await self.session.execute(
            select(Member)
            .where(member_group_filter(group_id), Member.is_deleted.is_(False))
            .order_by(Member.first_name)
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all())

    async def search(
        self,
        query: str,
        group_id=None,
        group_ids: set[UUID] | None = None,
        membership_status: str | None = None,
        group_name: str | None = None,
        designation: str | None = None,
        trustee_only: bool = False,
        role: RoleName | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Member]:
        items, _ = await self.search_detailed(
            query,
            group_id=group_id,
            group_ids=group_ids,
            membership_status=membership_status,
            group_name=group_name,
            designation=designation,
            trustee_only=trustee_only,
            role=role,
            limit=limit,
            offset=offset,
        )
        return items

    async def search_detailed(
        self,
        query: str,
        group_id=None,
        group_ids: set[UUID] | None = None,
        membership_status: str | None = None,
        group_name: str | None = None,
        location: str | None = None,
        member_id=None,
        designation: str | None = None,
        trustee_only: bool = False,
        role: RoleName | None = None,
        exclude_guests: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Member], int]:
        """Keyword search across every member field, plus the total count.

        Matches the member's own columns, full name combinations, spouse name,
        linked group, linked location (city, state), phone, membership number,
        and profile fields. Natural ranking prioritizes exact/prefix name matches.
        """
        where_cond, rank_expr = _build_member_search_expressions(query)

        stmt = (
            select(Member)
            .outerjoin(Location, Location.id == Member.location_id)
            .outerjoin(SocialGroup, SocialGroup.id == Member.group_id)
            .options(*MEMBER_PROFILE_LOADS)
            .where(Member.is_deleted.is_(False))
        )
        if where_cond is not None:
            stmt = stmt.where(where_cond)
        if group_id is not None:
            stmt = stmt.where(member_group_filter(group_id))
        if group_ids is not None:
            stmt = stmt.where(member_groups_filter(group_ids))
        if member_id is not None:
            stmt = stmt.where(Member.id == member_id)
        if membership_status is not None:
            stmt = stmt.where(Member.membership_status == membership_status)
        if group_name:
            stmt = stmt.where(group_name_filter(group_name))
        if trustee_only:
            stmt = stmt.where(post_holder_filter(role=role, group_id=group_id))
        elif role is not None:
            stmt = stmt.where(
                _user_role_exists(
                    frozenset(
                        {role.value}
                        | {
                            lbl
                            for lbl, res in LEGACY_ROLE_ALIASES.items()
                            if res is role
                        }
                    )
                )
            )
        if (designation or "").strip():
            stmt = stmt.where(designation_filter(designation.strip()))
        if exclude_guests:
            stmt = stmt.where(
                and_(
                    or_(
                        Member.profile_data["tag"].astext.is_(None),
                        Member.profile_data["tag"].astext != "GUEST",
                    ),
                    or_(
                        Member.profile_data["role"].astext.is_(None),
                        Member.profile_data["role"].astext != "GUEST",
                    ),
                    or_(
                        Member.user_id.is_(None),
                        Member.user_id.not_in(
                            select(User.id)
                            .join(Role, User.role_id == Role.id)
                            .where(Role.name == RoleName.GUEST.value)
                        ),
                    ),
                )
            )
        if location:
            _, _, location_needle, _ = like_patterns(location)
            stmt = stmt.where(
                or_(
                    contains_variants(Location.name, location),
                    contains_variants(Location.city, location),
                    contains_variants(Location.area, location),
                    contains_variants(Location.state, location),
                    contains_variants(SocialGroup.city, location),
                    contains_variants(SocialGroup.state, location),
                    contains_variants(Member.profile_data["city"].astext, location),
                    contains_variants(Member.profile_data["state"].astext, location),
                    contains_variants(Member.profile_data["area"].astext, location),
                    ilike_contains(Location.name, location_needle),
                )
            )

        total = (
            await self.session.execute(
                select(func.count()).select_from(stmt.subquery())
            )
        ).scalar_one()

        if rank_expr is not None:
            stmt = stmt.order_by(
                rank_expr.desc(),
                Member.first_name.asc(),
                Member.last_name.asc(),
                Member.id.asc(),
            )
        else:
            stmt = stmt.order_by(
                Member.first_name.asc(), Member.last_name.asc(), Member.id.asc()
            )

        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all()), int(total)

    @staticmethod
    def _trustee_term_condition(term: str):
        _, prefix, contains, _ = like_patterns(term)
        full_name = func.concat(Member.first_name, " ", func.coalesce(Member.last_name, ""))
        role_match = (
            select(User.id)
            .join(Role, Role.id == User.role_id)
            .where(
                User.id == Member.user_id,
                User.is_deleted.is_(False),
                ilike_contains(Role.name, contains),
            )
            .exists()
        )
        sg_sec = aliased(SocialGroup)
        sec_group_match = (
            select(MemberGroupMembership.id)
            .join(sg_sec, sg_sec.id == MemberGroupMembership.group_id)
            .where(
                MemberGroupMembership.member_id == Member.id,
                sg_sec.is_deleted.is_(False),
                or_(
                    contains_variants(sg_sec.name, term),
                    contains_variants(sg_sec.name_hi, term),
                    contains_variants(sg_sec.city, term),
                ),
            )
            .exists()
        )
        conds = [
            contains_variants(Member.first_name, term),
            contains_variants(Member.last_name, term),
            contains_variants(Member.first_name_hi, term),
            contains_variants(Member.last_name_hi, term),
            contains_variants(full_name, term),
            contains_variants(Member.profile_data["full_name"].astext, term),
            contains_variants(Member.post_holder_title, term),
            contains_variants(Member.profile_data["group_designation"].astext, term),
            role_match,
            contains_variants(Location.city, term),
            contains_variants(Location.name, term),
            contains_variants(Member.profile_data["city"].astext, term),
            contains_variants(SocialGroup.name, term),
            contains_variants(SocialGroup.name_hi, term),
            contains_variants(SocialGroup.city, term),
            contains_variants(Member.profile_data["social_group_name"].astext, term),
            sec_group_match,
            *phone_match_conditions(Member.contact_phone, term, min_digits=3),
            *phone_match_conditions(Member.search_phone_digits, term, min_digits=3),
            ilike_contains(Member.contact_email, contains),
            ilike_contains(Member.membership_number, contains),
            contains_variants(Member.search_latin, term),
            ilike_prefix(cast(Member.id, String), prefix),
        ]
        for ph_col in (Member.search_phonetic, Location.search_phonetic, SocialGroup.search_phonetic):
            ph = phonetic_match_condition(ph_col, term)
            if ph is not None:
                conds.append(ph)
        return or_(*conds)

    @classmethod
    def _trustee_token_score(cls, term: str):
        _, _, contains, _ = like_patterns(term)
        full_name = func.concat(Member.first_name, " ", func.coalesce(Member.last_name, ""))
        role_prefix = (
            select(User.id)
            .join(Role, Role.id == User.role_id)
            .where(User.id == Member.user_id, ilike_prefix(Role.name, f"{term}%"))
            .exists()
        )
        role_word = (
            select(User.id)
            .join(Role, Role.id == User.role_id)
            .where(User.id == Member.user_id, word_start_variants(Role.name, term))
            .exists()
        )
        role_sub = (
            select(User.id)
            .join(Role, Role.id == User.role_id)
            .where(User.id == Member.user_id, ilike_contains(Role.name, contains))
            .exists()
        )
        shorter_first = 40 - func.least(func.length(func.coalesce(Member.first_name, "")), 40)
        shorter_last = 40 - func.least(func.length(func.coalesce(Member.last_name, "")), 40)

        cases = [
            # 1. First name prefix (+ shorter name bonus)
            (
                or_(
                    prefix_variants(Member.first_name, term),
                    prefix_variants(Member.first_name_hi, term),
                ),
                10000 + shorter_first,
            ),
            # 2. Last name prefix (+ shorter name bonus)
            (
                or_(
                    prefix_variants(Member.last_name, term),
                    prefix_variants(Member.last_name_hi, term),
                ),
                9000 + shorter_last,
            ),
            # 3. designation, role prefix -> word-start
            (
                or_(
                    prefix_variants(Member.post_holder_title, term),
                    prefix_variants(Member.profile_data["group_designation"].astext, term),
                    role_prefix,
                ),
                8200,
            ),
            (
                or_(
                    word_start_variants(Member.post_holder_title, term),
                    word_start_variants(Member.profile_data["group_designation"].astext, term),
                    role_word,
                ),
                8000,
            ),
            # 4. city prefix -> word-start
            (
                or_(
                    prefix_variants(Location.city, term),
                    prefix_variants(Location.name, term),
                    prefix_variants(Member.profile_data["city"].astext, term),
                ),
                7200,
            ),
            (
                or_(
                    word_start_variants(Location.city, term),
                    word_start_variants(Location.name, term),
                    word_start_variants(Member.profile_data["city"].astext, term),
                ),
                7000,
            ),
            # 5. group_name prefix -> word-start
            (
                or_(
                    prefix_variants(SocialGroup.name, term),
                    prefix_variants(SocialGroup.name_hi, term),
                    prefix_variants(Member.profile_data["social_group_name"].astext, term),
                ),
                6200,
            ),
            (
                or_(
                    word_start_variants(SocialGroup.name, term),
                    word_start_variants(SocialGroup.name_hi, term),
                    word_start_variants(Member.profile_data["social_group_name"].astext, term),
                ),
                6000,
            ),
            # 6. full_name substring
            (
                or_(
                    contains_variants(Member.first_name, term),
                    contains_variants(Member.last_name, term),
                    contains_variants(full_name, term),
                    contains_variants(Member.profile_data["full_name"].astext, term),
                ),
                5000,
            ),
            # 7. designation, role substring
            (
                or_(
                    contains_variants(Member.post_holder_title, term),
                    contains_variants(Member.profile_data["group_designation"].astext, term),
                    role_sub,
                ),
                4500,
            ),
            # 8. city, group_name substring
            (
                or_(
                    contains_variants(Location.city, term),
                    contains_variants(Location.name, term),
                    contains_variants(Member.profile_data["city"].astext, term),
                    contains_variants(SocialGroup.name, term),
                    contains_variants(SocialGroup.name_hi, term),
                    contains_variants(Member.profile_data["social_group_name"].astext, term),
                ),
                4000,
            ),
            # 9. contact_phone, contact_email substring
            (
                or_(
                    *phone_match_conditions(Member.contact_phone, term, min_digits=3),
                    *phone_match_conditions(Member.search_phone_digits, term, min_digits=3),
                    ilike_contains(Member.contact_email, contains),
                ),
                3500,
            ),
        ]
        # 10. Phonetic fallback on full_name, city
        ph_conds = [
            c
            for c in (
                phonetic_match_condition(Member.search_phonetic, term),
                phonetic_match_condition(Location.search_phonetic, term),
            )
            if c is not None
        ]
        if ph_conds:
            cases.append((or_(*ph_conds), 2000))
        return case(*cases, else_=100)

    async def trustees_search_detailed(
        self,
        query: str | None = None,
        *,
        group_id=None,
        match_any_group: bool = False,
        is_current: bool | None = None,
        role: RoleName | None = None,
        designation: str | None = None,
        location: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Member], int]:
        """List or search post holders/trustees with role-priority idle sorting and 10-tier relevance ranking."""
        stmt = (
            select(Member)
            .outerjoin(Location, Location.id == Member.location_id)
            .outerjoin(SocialGroup, SocialGroup.id == Member.group_id)
            .options(*MEMBER_PROFILE_LOADS)
            .where(Member.is_deleted.is_(False))
        )
        if group_id is not None and match_any_group:
            stmt = stmt.where(member_group_filter(group_id))
            stmt = stmt.where(post_holder_filter(role))
        else:
            if group_id is not None:
                stmt = stmt.where(member_group_filter(group_id))
            stmt = stmt.where(post_holder_filter(role, group_id=group_id))

        if is_current is not None:
            current_status = "APPROVED"
            stmt = stmt.where(
                Member.membership_status == current_status
                if is_current
                else Member.membership_status != current_status
            )
        if (designation or "").strip():
            stmt = stmt.where(designation_filter(designation.strip()))
        if location:
            stmt = stmt.where(
                or_(
                    contains_variants(Location.city, location),
                    contains_variants(Location.name, location),
                    contains_variants(Member.profile_data["city"].astext, location),
                    contains_variants(SocialGroup.city, location),
                )
            )

        tokens = tokenize_search_query(query)
        rank_expr = None
        if tokens:
            clean_q = " ".join(tokens)
            where_cond = combine_token_search(
                self._trustee_term_condition(clean_q),
                tokens,
                self._trustee_term_condition,
            )
            stmt = stmt.where(where_cond)
            rank_expr = sum((self._trustee_token_score(t) for t in tokens[:6]), 0)

        idle_role_rank = case(
            (_user_role_exists(_TRUSTEE_ROLE_LABELS_BY_ROLE[RoleName.SUPER_ADMIN]), 0),
            (_user_role_exists(_TRUSTEE_ROLE_LABELS_BY_ROLE[RoleName.GROUP_ADMIN]), 1),
            else_=2,
        )

        total = (
            await self.session.execute(
                select(func.count()).select_from(stmt.subquery())
            )
        ).scalar_one()

        if rank_expr is not None:
            stmt = stmt.order_by(
                rank_expr.desc(),
                idle_role_rank.asc(),
                Member.first_name.asc(),
                Member.last_name.asc(),
                Member.id.asc(),
            )
        else:
            stmt = stmt.order_by(
                idle_role_rank.asc(),
                Member.first_name.asc(),
                Member.last_name.asc(),
                Member.id.asc(),
            )

        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all()), int(total)
