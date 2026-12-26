from __future__ import annotations

from uuid import UUID

from sqlalchemy import String, and_, case, cast, func, or_, select
from sqlalchemy.orm import aliased, selectinload

from app.core.constants import LEGACY_ROLE_ALIASES, RoleName
from app.models.family import FamilyMember
from app.models.group import SocialGroup
from app.models.location import Location
from app.models.member import Member
from app.models.member_group import MemberGroupMembership
from app.models.professional import ProfessionalInformation
from app.models.user import Role, User
from app.repositories.base_repository import BaseRepository
from app.repositories.search_utils import (
    combine_token_search,
    ilike_contains,
    ilike_exact,
    ilike_prefix,
    ilike_word_prefix,
    like_patterns,
    phone_match_conditions,
    phone_prefix_conditions,
)
from app.utils.helpers import is_valid_uuid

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


def group_name_filter(group_name: str):
    """Case-insensitive match of a member's social group by name.

    A member's group name lives in one of two places: the free-text
    ``social_group_name`` kept in ``members.profile_data`` (sheet imports and
    members never linked to a group), or the linked ``social_groups`` row when
    ``group_id`` is set. Either may match, so the filter can never hide a member
    whose name is stored on the other side.
    """
    needle = group_name.strip().casefold()
    # Stored names may carry stray padding (sheet imports and free-text edits do
    # not trim), while the filter value comes from the trimmed option list, so
    # both sides are trimmed before the case-insensitive comparison.
    profile_name = func.lower(
        func.trim(Member.profile_data["social_group_name"].astext)
    )
    linked_group = (
        select(MemberGroupMembership.id)
        .join(SocialGroup, SocialGroup.id == MemberGroupMembership.group_id)
        .where(
            MemberGroupMembership.member_id == Member.id,
            SocialGroup.is_deleted.is_(False),
            func.lower(func.trim(SocialGroup.name)) == needle,
        )
        .exists()
    )
    legacy_linked = (
        select(SocialGroup.id)
        .where(
            SocialGroup.id == Member.group_id,
            SocialGroup.is_deleted.is_(False),
            func.lower(func.trim(SocialGroup.name)) == needle,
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
    escaped, prefix, contains, word_prefix = like_patterns(term)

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

    spouse_rel_types = ["spouse", "wife", "husband"]
    spouse_name_exists = (
        select(FamilyMember.id)
        .where(
            FamilyMember.member_id == Member.id,
            func.lower(FamilyMember.relationship_type).in_(spouse_rel_types),
            or_(
                ilike_contains(FamilyMember.name, contains),
                ilike_contains(FamilyMember.name_hi, contains),
            ),
        )
        .exists()
    )
    spouse_phone_exists = (
        select(FamilyMember.id)
        .where(
            FamilyMember.member_id == Member.id,
            func.lower(FamilyMember.relationship_type).in_(spouse_rel_types),
            or_(*phone_match_conditions(FamilyMember.contact_phone, term)),
        )
        .exists()
    )
    secondary_group_exists = (
        select(MemberGroupMembership.id)
        .join(SocialGroup, SocialGroup.id == MemberGroupMembership.group_id)
        .where(
            MemberGroupMembership.member_id == Member.id,
            SocialGroup.is_deleted.is_(False),
            or_(
                ilike_contains(SocialGroup.name, contains),
                ilike_contains(SocialGroup.name_hi, contains),
                ilike_contains(SocialGroup.group_id, contains),
                ilike_contains(SocialGroup.city, contains),
                ilike_contains(SocialGroup.state, contains),
            ),
        )
        .exists()
    )

    conditions = [
        # Names & Hindi names
        ilike_contains(Member.first_name, contains),
        ilike_contains(Member.middle_name, contains),
        ilike_contains(Member.last_name, contains),
        ilike_contains(Member.first_name_hi, contains),
        ilike_contains(Member.middle_name_hi, contains),
        ilike_contains(Member.last_name_hi, contains),
        ilike_contains(full_name_first_last, contains),
        ilike_contains(full_name_with_middle, contains),
        ilike_contains(full_name_last_first, contains),
        ilike_contains(Member.profile_data["full_name"].astext, contains),
        # Contact & membership
        ilike_contains(Member.contact_email, contains),
        *phone_match_conditions(Member.contact_phone, term),
        *phone_match_conditions(Member.profile_data["phone"].astext, term),
        *phone_match_conditions(Member.profile_data["mobile_number"].astext, term),
        ilike_contains(Member.membership_number, contains),
        ilike_contains(Member.address_line, contains),
        ilike_contains(Member.address_line_hi, contains),
        ilike_contains(Member.occupation_summary, contains),
        ilike_contains(Member.occupation_summary_hi, contains),
        ilike_contains(Member.post_holder_title, contains),
        # Spouse fields (profile_data + family_members)
        ilike_contains(Member.profile_data["spouse_name"].astext, contains),
        *phone_match_conditions(Member.profile_data["spouse_mobile"].astext, term),
        spouse_name_exists,
        spouse_phone_exists,
        # Location fields (City, State, Area, Pincode, Address)
        ilike_contains(Location.name, contains),
        ilike_contains(Location.city, contains),
        ilike_contains(Location.state, contains),
        ilike_contains(Location.area, contains),
        ilike_contains(Location.pincode, contains),
        ilike_contains(Member.profile_data["city"].astext, contains),
        ilike_contains(Member.profile_data["state"].astext, contains),
        ilike_contains(Member.profile_data["area"].astext, contains),
        ilike_contains(Member.profile_data["address"].astext, contains),
        ilike_contains(Member.profile_data["pincode"].astext, contains),
        # Social Group (primary, secondary memberships, and free-text sheet group)
        ilike_contains(SocialGroup.name, contains),
        ilike_contains(SocialGroup.name_hi, contains),
        ilike_contains(SocialGroup.group_id, contains),
        ilike_contains(SocialGroup.city, contains),
        ilike_contains(SocialGroup.state, contains),
        secondary_group_exists,
        ilike_contains(Member.profile_data["social_group_name"].astext, contains),
        ilike_contains(
            Member.profile_data["social_group_association_name"].astext, contains
        ),
        # Occupation / Education / Designation
        ilike_contains(Member.profile_data["member_occupation"].astext, contains),
        ilike_contains(Member.profile_data["member_education"].astext, contains),
        ilike_contains(Member.profile_data["company_name"].astext, contains),
        ilike_contains(Member.profile_data["group_designation"].astext, contains),
        # Member ID & Group ID prefix
        ilike_prefix(cast(Member.id, String), prefix),
        ilike_prefix(cast(Member.group_id, String), prefix),
    ]

    if is_valid_uuid(term):
        parsed_uuid = UUID(term)
        conditions.extend([Member.id == parsed_uuid, Member.group_id == parsed_uuid])

    return or_(*conditions)


def _build_member_search_expressions(query: str):
    clean_q = query.strip()
    if not clean_q:
        return None, None

    escaped, prefix, contains, word_prefix = like_patterns(clean_q)
    tokens = [t for t in clean_q.split() if t]

    full_name_first_last = func.concat(
        Member.first_name, " ", func.coalesce(Member.last_name, "")
    )
    spouse_rel_types = ["spouse", "wife", "husband"]
    spouse_name_prefix_exists = (
        select(FamilyMember.id)
        .where(
            FamilyMember.member_id == Member.id,
            func.lower(FamilyMember.relationship_type).in_(spouse_rel_types),
            ilike_prefix(FamilyMember.name, prefix),
        )
        .exists()
    )
    spouse_name_word_exists = (
        select(FamilyMember.id)
        .where(
            FamilyMember.member_id == Member.id,
            func.lower(FamilyMember.relationship_type).in_(spouse_rel_types),
            ilike_word_prefix(FamilyMember.name, word_prefix),
        )
        .exists()
    )
    spouse_name_exists = (
        select(FamilyMember.id)
        .where(
            FamilyMember.member_id == Member.id,
            func.lower(FamilyMember.relationship_type).in_(spouse_rel_types),
            ilike_contains(FamilyMember.name, contains),
        )
        .exists()
    )
    spouse_phone_exists = (
        select(FamilyMember.id)
        .where(
            FamilyMember.member_id == Member.id,
            func.lower(FamilyMember.relationship_type).in_(spouse_rel_types),
            or_(*phone_match_conditions(FamilyMember.contact_phone, clean_q)),
        )
        .exists()
    )

    single_needle_match = _member_term_conditions(clean_q)
    where_condition = combine_token_search(
        single_needle_match, tokens, _member_term_conditions
    )

    rank_expr = case(
        # 1. Exact matches on primary identity fields
        (ilike_exact(Member.first_name, escaped), 1),
        (ilike_exact(Member.last_name, escaped), 1),
        (ilike_exact(full_name_first_last, escaped), 1),
        (ilike_exact(Member.profile_data["full_name"].astext, escaped), 1),
        (ilike_exact(Member.membership_number, escaped), 1),
        # 2. Prefix matches on person name & surname
        (ilike_prefix(Member.first_name, prefix), 2),
        (ilike_prefix(Member.last_name, prefix), 3),
        (ilike_prefix(full_name_first_last, prefix), 4),
        (ilike_prefix(Member.profile_data["full_name"].astext, prefix), 4),
        # 3. Word-start matches on full name / surname
        (ilike_word_prefix(Member.first_name, word_prefix), 5),
        (ilike_word_prefix(Member.last_name, word_prefix), 5),
        (ilike_word_prefix(full_name_first_last, word_prefix), 5),
        (ilike_word_prefix(Member.profile_data["full_name"].astext, word_prefix), 5),
        # 4. Spouse name prefix / word-start
        (ilike_prefix(Member.profile_data["spouse_name"].astext, prefix), 6),
        (spouse_name_prefix_exists, 6),
        (ilike_word_prefix(Member.profile_data["spouse_name"].astext, word_prefix), 7),
        (spouse_name_word_exists, 7),
        # 5. City / state / area prefix
        (ilike_prefix(Location.city, prefix), 8),
        (ilike_prefix(Member.profile_data["city"].astext, prefix), 8),
        (ilike_prefix(Location.name, prefix), 8),
        (ilike_prefix(Location.area, prefix), 9),
        (ilike_prefix(Member.profile_data["area"].astext, prefix), 9),
        (ilike_prefix(Location.state, prefix), 10),
        (ilike_prefix(Member.profile_data["state"].astext, prefix), 10),
        # 6. Group / membership / phone prefix
        (ilike_prefix(SocialGroup.name, prefix), 11),
        (ilike_prefix(SocialGroup.group_id, prefix), 11),
        (ilike_prefix(Member.profile_data["social_group_name"].astext, prefix), 11),
        (ilike_prefix(Member.membership_number, prefix), 12),
        (or_(*phone_prefix_conditions(Member.contact_phone, clean_q)), 12),
        (or_(*phone_prefix_conditions(Member.profile_data["spouse_mobile"].astext, clean_q)), 13),
        # 7. Substring matches on person, spouse, city, phone, group
        (ilike_contains(Member.first_name, contains), 14),
        (ilike_contains(Member.last_name, contains), 15),
        (ilike_contains(full_name_first_last, contains), 16),
        (ilike_contains(Member.profile_data["full_name"].astext, contains), 16),
        (ilike_contains(Member.profile_data["spouse_name"].astext, contains), 17),
        (spouse_name_exists, 17),
        (ilike_contains(Location.city, contains), 18),
        (ilike_contains(Member.profile_data["city"].astext, contains), 18),
        (ilike_contains(Location.state, contains), 19),
        (or_(*phone_match_conditions(Member.contact_phone, clean_q)), 20),
        (or_(*phone_match_conditions(Member.profile_data["spouse_mobile"].astext, clean_q)), 21),
        (spouse_phone_exists, 21),
        (ilike_contains(Member.membership_number, contains), 22),
        (ilike_contains(SocialGroup.name, contains), 23),
        else_=30,
    )

    return where_condition, rank_expr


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
            select(Member).where(Member.user_id == user_id)
        )
        return result.scalar_one_or_none()

    async def get_by_membership_number(self, number: str) -> Member | None:
        result = await self.session.execute(
            select(Member).where(Member.membership_number == number)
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
            func.trim(User.phone_number).in_(candidates)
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
        membership_status: str | None = None,
        group_name: str | None = None,
        designation: str | None = None,
        trustee_only: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Member]:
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
        if membership_status is not None:
            stmt = stmt.where(Member.membership_status == membership_status)
        if group_name:
            stmt = stmt.where(group_name_filter(group_name))
        if trustee_only:
            stmt = stmt.where(post_holder_filter(group_id=group_id))
        if (designation or "").strip():
            stmt = stmt.where(designation_filter(designation.strip()))

        if rank_expr is not None:
            stmt = stmt.order_by(
                rank_expr.asc(), Member.first_name.asc(), Member.last_name.asc()
            )
        else:
            stmt = stmt.order_by(Member.first_name.asc(), Member.last_name.asc())

        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all())

    async def search_detailed(
        self,
        query: str,
        group_id=None,
        membership_status: str | None = None,
        group_name: str | None = None,
        location: str | None = None,
        member_id=None,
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
        if member_id is not None:
            stmt = stmt.where(Member.id == member_id)
        if membership_status is not None:
            stmt = stmt.where(Member.membership_status == membership_status)
        if group_name:
            stmt = stmt.where(group_name_filter(group_name))
        if location:
            _, _, location_needle, _ = like_patterns(location)
            stmt = stmt.where(
                or_(
                    ilike_contains(Location.name, location_needle),
                    ilike_contains(Location.city, location_needle),
                    ilike_contains(Location.area, location_needle),
                    ilike_contains(Location.state, location_needle),
                    ilike_contains(SocialGroup.city, location_needle),
                    ilike_contains(SocialGroup.state, location_needle),
                    ilike_contains(Member.profile_data["city"].astext, location_needle),
                    ilike_contains(Member.profile_data["state"].astext, location_needle),
                    ilike_contains(Member.profile_data["area"].astext, location_needle),
                )
            )

        total = (
            await self.session.execute(
                select(func.count()).select_from(stmt.subquery())
            )
        ).scalar_one()

        if rank_expr is not None:
            stmt = stmt.order_by(
                rank_expr.asc(), Member.first_name.asc(), Member.last_name.asc()
            )
        else:
            stmt = stmt.order_by(Member.first_name.asc(), Member.last_name.asc())

        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all()), int(total)
