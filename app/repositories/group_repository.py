from __future__ import annotations

import uuid

from sqlalchemy import String, and_, case, cast, delete, func, or_, select, text, update
from sqlalchemy.orm import aliased

from app.models.fee import Fee
from app.models.group import SocialGroup
from app.models.group_payment_obligation import GroupPaymentObligation
from app.models.location import Location
from app.models.media import Media
from app.models.member import Member
from app.models.member_group import MemberGroupMembership
from app.models.news import News
from app.models.trustee import Trustee
from app.repositories.base_repository import BaseRepository
from app.repositories.search_utils import (
    combine_token_search,
    contains_variants,
    exact_variants,
    ilike_contains,
    ilike_prefix,
    like_patterns,
    phone_match_conditions,
    phonetic_match_condition,
    prefix_variants,
    word_start_variants,
)
from app.utils.helpers import is_valid_uuid
from app.utils.search_normalize import tokenize_search_query

#: Tables whose ``group_id`` FK is ``ON DELETE CASCADE``. A hard delete would
#: silently destroy these rows, so the delete route checks them first and
#: unlinks them instead when it is explicitly allowed to proceed.
CASCADE_DEPENDENT_MODELS = (News, Fee, Trustee, Media)


class GroupRepository(BaseRepository[SocialGroup]):
    model = SocialGroup

    async def get_by_id(self, instance_id: uuid.UUID) -> SocialGroup | None:
        """A soft-deleted group reads as missing, so it cannot be fetched,
        edited or deleted a second time."""
        result = await self.session.execute(
            select(SocialGroup).where(
                SocialGroup.id == instance_id,
                SocialGroup.is_deleted.is_(False),
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _group_term_condition(term: str, *, include_members: bool = True):
        _, prefix, contains, _ = like_patterns(term)
        loc_sub = aliased(Location)
        location_match = SocialGroup.location_id.in_(
            select(loc_sub.id).where(
                or_(
                    contains_variants(loc_sub.name, term),
                    contains_variants(loc_sub.name_hi, term),
                    contains_variants(loc_sub.city, term),
                    contains_variants(loc_sub.area, term),
                    contains_variants(loc_sub.state, term),
                    ilike_contains(loc_sub.pincode, contains),
                    contains_variants(loc_sub.search_latin, term),
                )
            )
        )
        conditions = [
            contains_variants(SocialGroup.name, term),
            contains_variants(SocialGroup.name_hi, term),
            ilike_contains(SocialGroup.group_id, contains),
            contains_variants(SocialGroup.city, term),
            contains_variants(SocialGroup.state, term),
            contains_variants(SocialGroup.category, term),
            contains_variants(SocialGroup.description, term),
            contains_variants(SocialGroup.description_hi, term),
            contains_variants(SocialGroup.address, term),
            contains_variants(SocialGroup.contact_name, term),
            contains_variants(SocialGroup.contact_name_hi, term),
            ilike_contains(SocialGroup.contact_email, contains),
            contains_variants(SocialGroup.search_latin, term),
            *phone_match_conditions(SocialGroup.contact_phone, term, min_digits=3),
            ilike_prefix(cast(SocialGroup.id, String), prefix),
            location_match,
        ]
        ph_group = phonetic_match_condition(SocialGroup.search_phonetic, term)
        if ph_group is not None:
            conditions.append(ph_group)
        ph_loc = phonetic_match_condition(loc_sub.search_phonetic, term)
        if ph_loc is not None:
            conditions.append(
                SocialGroup.location_id.in_(select(loc_sub.id).where(ph_loc))
            )

        if include_members:
            member_link_match = or_(
                Member.group_id == SocialGroup.id,
                select(MemberGroupMembership.id)
                .where(
                    MemberGroupMembership.member_id == Member.id,
                    MemberGroupMembership.group_id == SocialGroup.id,
                )
                .exists(),
            )
            member_match = (
                select(Member.id)
                .where(
                    member_link_match,
                    Member.is_deleted.is_(False),
                    or_(
                        contains_variants(Member.first_name, term),
                        contains_variants(Member.middle_name, term),
                        contains_variants(Member.last_name, term),
                        contains_variants(Member.first_name_hi, term),
                        contains_variants(Member.last_name_hi, term),
                        ilike_contains(Member.membership_number, contains),
                        ilike_contains(Member.contact_email, contains),
                        *phone_match_conditions(Member.contact_phone, term, min_digits=3),
                        contains_variants(Member.profile_data["full_name"].astext, term),
                        contains_variants(Member.profile_data["spouse_name"].astext, term),
                        *phone_match_conditions(
                            Member.profile_data["spouse_mobile"].astext, term, min_digits=3
                        ),
                        contains_variants(Member.profile_data["city"].astext, term),
                        contains_variants(Member.profile_data["area"].astext, term),
                        contains_variants(Member.search_latin, term),
                    ),
                )
                .correlate(SocialGroup)
                .exists()
            )
            conditions.append(member_match)
        if is_valid_uuid(term):
            conditions.append(SocialGroup.id == uuid.UUID(term))
        return or_(*conditions)

    @staticmethod
    def _group_token_score(term: str):
        _, prefix, contains, _ = like_patterns(term)
        shorter_name = 40 - func.least(func.length(func.coalesce(SocialGroup.name, "")), 40)
        cases = [
            # 1. Group name prefix on EN / HI (+ shorter name & exact bonus)
            (
                or_(
                    exact_variants(SocialGroup.name, term),
                    exact_variants(SocialGroup.name_hi, term),
                    ilike_prefix(SocialGroup.group_id, prefix),
                ),
                11000 + shorter_name,
            ),
            (
                or_(
                    prefix_variants(SocialGroup.name, term),
                    prefix_variants(SocialGroup.name_hi, term),
                ),
                10000 + shorter_name,
            ),
            # 2. Word-start match on name, name_hi
            (
                or_(
                    word_start_variants(SocialGroup.name, term),
                    word_start_variants(SocialGroup.name_hi, term),
                ),
                9000 + shorter_name,
            ),
            # 3. city, location prefix -> word-start
            (
                or_(
                    prefix_variants(SocialGroup.city, term),
                    prefix_variants(Location.city, term),
                    prefix_variants(Location.name, term),
                ),
                8200,
            ),
            (
                or_(
                    word_start_variants(SocialGroup.city, term),
                    word_start_variants(Location.city, term),
                    word_start_variants(Location.name, term),
                ),
                8000,
            ),
            # 4. name, name_hi substring
            (
                or_(
                    contains_variants(SocialGroup.name, term),
                    contains_variants(SocialGroup.name_hi, term),
                    ilike_contains(SocialGroup.group_id, contains),
                ),
                7000,
            ),
            # 5. city, location substring
            (
                or_(
                    contains_variants(SocialGroup.city, term),
                    contains_variants(Location.city, term),
                    contains_variants(Location.name, term),
                    contains_variants(Location.area, term),
                    contains_variants(SocialGroup.state, term),
                ),
                6000,
            ),
            # 6. category prefix -> substring
            (prefix_variants(SocialGroup.category, term), 5200),
            (contains_variants(SocialGroup.category, term), 5000),
            # 7. description substring (+ latinized fallback)
            (
                or_(
                    contains_variants(SocialGroup.description, term),
                    contains_variants(SocialGroup.description_hi, term),
                    contains_variants(SocialGroup.search_latin, term),
                ),
                4000,
            ),
        ]
        # 8. Phonetic fallback on name, name_hi, city (token len >= 3, phonetic len >= 2)
        ph_conds = [
            c
            for c in (
                phonetic_match_condition(SocialGroup.search_phonetic, term),
                phonetic_match_condition(Location.search_phonetic, term),
            )
            if c is not None
        ]
        if ph_conds:
            cases.append((or_(*ph_conds), 2000))
        return case(*cases, else_=100)

    async def search(
        self,
        query: str,
        group_id=None,
        group_ids: set[uuid.UUID] | None = None,
        status: str | None = None,
        city: str | None = None,
        category: str | None = None,
        active_only: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[SocialGroup]:
        rows, _ = await self.search_detailed(
            query,
            group_id=group_id,
            group_ids=group_ids,
            status=status,
            city=city,
            category=category,
            active_only=active_only,
            include_members=False,
            limit=limit,
            offset=offset,
        )
        return [row[0] for row in rows]

    async def search_detailed(
        self,
        query: str | None,
        group_id=None,
        group_ids: set[uuid.UUID] | None = None,
        status: str | None = None,
        location: str | None = None,
        city: str | None = None,
        category: str | None = None,
        active_only: bool = False,
        include_members: bool = True,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[tuple[SocialGroup, str | None, int]], int]:
        """Keyword search across a group's own fields, its location and (optionally) members."""
        tokens = tokenize_search_query(query)
        where_condition = None
        rank_expr = None
        if tokens:
            clean_q = " ".join(tokens)
            single_needle_match = self._group_term_condition(
                clean_q, include_members=include_members
            )
            where_condition = combine_token_search(
                single_needle_match,
                tokens,
                lambda t: self._group_term_condition(t, include_members=include_members),
            )
            rank_expr = sum((self._group_token_score(t) for t in tokens[:6]), 0) + case(
                (exact_variants(SocialGroup.name, clean_q), 4000),
                (exact_variants(SocialGroup.name_hi, clean_q), 4000),
                (prefix_variants(SocialGroup.name, clean_q), 2000),
                else_=0,
            )

        member_count = (
            select(func.count(func.distinct(Member.id)))
            .where(
                Member.is_deleted.is_(False),
                or_(
                    Member.group_id == SocialGroup.id,
                    select(MemberGroupMembership.id)
                    .where(
                        MemberGroupMembership.member_id == Member.id,
                        MemberGroupMembership.group_id == SocialGroup.id,
                    )
                    .exists(),
                ),
            )
            .correlate(SocialGroup)
            .scalar_subquery()
        )
        stmt = (
            select(SocialGroup, Location.name, member_count)
            .outerjoin(Location, Location.id == SocialGroup.location_id)
            .where(SocialGroup.is_deleted.is_(False))
        )
        if where_condition is not None:
            stmt = stmt.where(where_condition)
        if group_id is not None:
            stmt = stmt.where(SocialGroup.id == group_id)
        if group_ids is not None:
            if not group_ids:
                stmt = stmt.where(SocialGroup.id.is_(None))
            else:
                stmt = stmt.where(SocialGroup.id.in_(group_ids))
        if status is not None:
            stmt = stmt.where(SocialGroup.status == status)
        if active_only:
            stmt = stmt.where(
                SocialGroup.is_active.is_(True),
                func.upper(func.trim(SocialGroup.status)) == "ACTIVE",
            )
        if city:
            loc_city_sub = aliased(Location)
            stmt = stmt.where(
                or_(
                    contains_variants(SocialGroup.city, city),
                    contains_variants(Location.city, city),
                    contains_variants(Location.name, city),
                    SocialGroup.location_id.in_(
                        select(loc_city_sub.id).where(
                            or_(
                                contains_variants(loc_city_sub.city, city),
                                contains_variants(loc_city_sub.name, city),
                            )
                        )
                    ),
                )
            )
        if category:
            stmt = stmt.where(
                func.lower(func.trim(func.coalesce(SocialGroup.category, "")))
                == category.strip().lower()
            )
        if location:
            loc_filter_sub = aliased(Location)
            stmt = stmt.where(
                or_(
                    contains_variants(SocialGroup.city, location),
                    contains_variants(SocialGroup.state, location),
                    SocialGroup.location_id.in_(
                        select(loc_filter_sub.id).where(
                            or_(
                                contains_variants(loc_filter_sub.name, location),
                                contains_variants(loc_filter_sub.city, location),
                                contains_variants(loc_filter_sub.area, location),
                                contains_variants(loc_filter_sub.state, location),
                            )
                        )
                    ),
                )
            )

        total = (
            await self.session.execute(
                select(func.count()).select_from(stmt.subquery())
            )
        ).scalar_one()

        if rank_expr is not None:
            stmt = stmt.order_by(
                rank_expr.desc(), SocialGroup.name.asc(), SocialGroup.id.asc()
            )
        else:
            stmt = stmt.order_by(SocialGroup.name.asc(), SocialGroup.id.asc())

        result = await self.session.execute(stmt.limit(limit).offset(offset))
        rows = [(row[0], row[1], int(row[2] or 0)) for row in result.all()]
        return rows, int(total)

    async def get_by_name(self, name: str) -> SocialGroup | None:
        # A soft-deleted group must not be returned: otherwise re-creating a
        # deleted group's name would hand back the deleted row, which is then
        # invisible in the listing. The name is free again after a delete.
        #
        # The match ignores case and surrounding padding because names arrive
        # from free-text intake (sheets, manual entry), so the same group can be
        # re-submitted as "Jssg professional unity" after "JSSG Professional
        # Unity" already exists. ``POST /groups`` then returns the existing row
        # instead of creating a second one.
        needle = name.strip().lower()
        result = await self.session.execute(
            select(SocialGroup)
            .where(
                func.lower(func.trim(SocialGroup.name)) == needle,
                SocialGroup.is_deleted.is_(False),
            )
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def count_live_dependents(self, group_id: uuid.UUID) -> dict[str, int]:
        """Non-deleted rows per cascade table that point at this group.

        Soft-deleted dependents are ignored: they are already hidden, so a
        group can still be removed when only a soft-deleted file or article
        references it.
        """
        counts: dict[str, int] = {}
        for model in CASCADE_DEPENDENT_MODELS:
            stmt = select(func.count()).select_from(model).where(
                model.group_id == group_id, model.is_deleted.is_(False)
            )
            counts[model.__tablename__] = int(
                (await self.session.execute(stmt)).scalar_one()
            )
        return counts

    async def hard_delete(self, group: SocialGroup) -> None:
        """Physically delete a group, unlinked from its cascade dependents.

        Every ``CASCADE_DEPENDENT_MODELS`` row that points at the group is
        unlinked (``group_id = NULL``) first, so the FK cascade has nothing to
        destroy. Members are rehomed through their memberships first, so
        removing a group promotes the next group instead of silently dropping
        the membership. ``users``/``advertisements``/``events`` are
        ``ON DELETE SET NULL`` and unlink themselves.
        """
        from app.services.member_group_service import detach_group

        await detach_group(self.session, group.id)
        for model in CASCADE_DEPENDENT_MODELS:
            if model is Trustee:
                continue
            await self.session.execute(
                update(model).where(model.group_id == group.id).values(group_id=None)
            )
        await self.session.execute(
            delete(Trustee).where(Trustee.group_id == group.id)
        )
        await self.session.execute(
            update(GroupPaymentObligation)
            .where(GroupPaymentObligation.group_id == group.id)
            .values(group_id=None)
        )
        await self.session.execute(
            text(
                "UPDATE members SET profile_data = profile_data - 'social_group_name' "
                "WHERE group_id IS NULL AND trim(profile_data->>'social_group_name') = :gname"
            ),
            {"gname": group.name.strip()},
        )
        from app.core.constants import RoleName
        from app.models.user import Role, User
        from app.repositories.user_repository import UserRepository
        from app.services.member_group_service import (
            clear_admin_post_holder_markers,
            sync_group_member_role,
        )

        demoted_user_ids = list(
            (
                await self.session.execute(
                    select(User.id).where(User.group_id == group.id)
                )
            ).scalars().all()
        )
        member_role_id = (
            await self.session.execute(
                select(Role.id).where(Role.name == RoleName.MEMBER.value)
            )
        ).scalar_one_or_none()
        if member_role_id:
            await self.session.execute(
                update(User)
                .where(User.group_id == group.id)
                .values(role_id=member_role_id, group_id=None)
            )
        await UserRepository(self.session).revoke_all_tokens_for_user_ids(demoted_user_ids)
        for uid in demoted_user_ids:
            await sync_group_member_role(
                self.session, uid, RoleName.MEMBER.value, group_id=group.id
            )
            await clear_admin_post_holder_markers(self.session, uid)
        await self.session.delete(group)
        await self.session.flush()

    async def get_member_counts(
        self, group_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        """Calculate member counts for a list of group IDs in a single aggregated query.

        Unifies the legacy Member.group_id pointer and MemberGroupMembership
        many-to-many associations, counting only unique approved, non-deleted members.
        """
        if not group_ids:
            return {}

        from app.core.constants import MemberStatus

        legacy_links = select(
            Member.group_id.label("group_id"),
            Member.id.label("member_id"),
        ).where(
            Member.is_deleted.is_(False),
            Member.membership_status == MemberStatus.APPROVED.value,
            Member.group_id.in_(group_ids),
        )

        membership_links = (
            select(
                MemberGroupMembership.group_id.label("group_id"),
                MemberGroupMembership.member_id.label("member_id"),
            )
            .select_from(MemberGroupMembership)
            .join(Member, Member.id == MemberGroupMembership.member_id)
            .where(
                Member.is_deleted.is_(False),
                Member.membership_status == MemberStatus.APPROVED.value,
                MemberGroupMembership.group_id.in_(group_ids),
            )
        )

        unioned = legacy_links.union(membership_links).subquery("unioned_links")
        stmt = (
            select(
                unioned.c.group_id,
                func.count(func.distinct(unioned.c.member_id)).label("member_count"),
            )
            .group_by(unioned.c.group_id)
        )
        result = await self.session.execute(stmt)
        return {row[0]: int(row[1]) for row in result.all()}

    async def get_post_holder_counts(
        self, group_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        """Calculate post holder counts for a list of group IDs in a single aggregated query.

        Counts only distinct approved, non-deleted members marked as post holders (or qualifying as trustees).
        """
        if not group_ids:
            return {}

        from app.core.constants import MemberStatus
        from app.repositories.member_repository import post_holder_filter

        legacy_links = select(
            Member.group_id.label("group_id"),
            Member.id.label("member_id"),
        ).where(
            Member.is_deleted.is_(False),
            Member.membership_status == MemberStatus.APPROVED.value,
            Member.group_id.in_(group_ids),
            post_holder_filter(group_id=Member.group_id),
        )

        membership_links = (
            select(
                MemberGroupMembership.group_id.label("group_id"),
                MemberGroupMembership.member_id.label("member_id"),
            )
            .select_from(MemberGroupMembership)
            .join(Member, Member.id == MemberGroupMembership.member_id)
            .where(
                Member.is_deleted.is_(False),
                Member.membership_status == MemberStatus.APPROVED.value,
                MemberGroupMembership.group_id.in_(group_ids),
                post_holder_filter(group_id=MemberGroupMembership.group_id),
            )
        )

        unioned = legacy_links.union(membership_links).subquery("unioned_post_holder_links")
        stmt = (
            select(
                unioned.c.group_id,
                func.count(func.distinct(unioned.c.member_id)).label("post_holder_count"),
            )
            .group_by(unioned.c.group_id)
        )
        result = await self.session.execute(stmt)
        return {row[0]: int(row[1]) for row in result.all()}

    async def get_eligible_member_counts(
        self, group_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        """Calculate eligible (approved, non-deleted) member counts for group IDs.

        Uses distinct member IDs and excludes rejected, blocked, inactive, or pending members.
        """
        if not group_ids:
            return {}

        from app.core.constants import MemberStatus

        legacy_links = select(
            Member.group_id.label("group_id"),
            Member.id.label("member_id"),
        ).where(
            Member.is_deleted.is_(False),
            Member.membership_status == MemberStatus.APPROVED.value,
            Member.group_id.in_(group_ids),
        )

        membership_links = (
            select(
                MemberGroupMembership.group_id.label("group_id"),
                MemberGroupMembership.member_id.label("member_id"),
            )
            .select_from(MemberGroupMembership)
            .join(Member, Member.id == MemberGroupMembership.member_id)
            .where(
                Member.is_deleted.is_(False),
                Member.membership_status == MemberStatus.APPROVED.value,
                MemberGroupMembership.group_id.in_(group_ids),
            )
        )

        unioned = legacy_links.union(membership_links).subquery("unioned_eligible_links")
        stmt = (
            select(
                unioned.c.group_id,
                func.count(func.distinct(unioned.c.member_id)).label("eligible_count"),
            )
            .group_by(unioned.c.group_id)
        )
        result = await self.session.execute(stmt)
        return {row[0]: int(row[1]) for row in result.all()}

