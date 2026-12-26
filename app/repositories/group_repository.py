from __future__ import annotations

import uuid

from sqlalchemy import String, and_, case, cast, delete, func, or_, select, text, update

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
    ilike_contains,
    ilike_exact,
    ilike_prefix,
    ilike_word_prefix,
    like_patterns,
    phone_match_conditions,
)
from app.utils.helpers import is_valid_uuid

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
        escaped, prefix, contains, _ = like_patterns(term)
        location_match = SocialGroup.location_id.in_(
            select(Location.id).where(
                or_(
                    ilike_contains(Location.name, contains),
                    ilike_contains(Location.city, contains),
                    ilike_contains(Location.area, contains),
                    ilike_contains(Location.state, contains),
                    ilike_contains(Location.pincode, contains),
                )
            )
        )
        conditions = [
            ilike_contains(SocialGroup.name, contains),
            ilike_contains(SocialGroup.name_hi, contains),
            ilike_contains(SocialGroup.group_id, contains),
            ilike_contains(SocialGroup.city, contains),
            ilike_contains(SocialGroup.state, contains),
            ilike_contains(SocialGroup.description, contains),
            ilike_contains(SocialGroup.address, contains),
            ilike_contains(SocialGroup.contact_name, contains),
            ilike_contains(SocialGroup.contact_email, contains),
            *phone_match_conditions(SocialGroup.contact_phone, term),
            ilike_prefix(cast(SocialGroup.id, String), prefix),
            location_match,
        ]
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
                        ilike_contains(Member.first_name, contains),
                        ilike_contains(Member.middle_name, contains),
                        ilike_contains(Member.last_name, contains),
                        ilike_contains(Member.membership_number, contains),
                        ilike_contains(Member.contact_email, contains),
                        *phone_match_conditions(Member.contact_phone, term),
                        ilike_contains(Member.profile_data["full_name"].astext, contains),
                        ilike_contains(Member.profile_data["spouse_name"].astext, contains),
                        *phone_match_conditions(
                            Member.profile_data["spouse_mobile"].astext, term
                        ),
                        ilike_contains(Member.profile_data["city"].astext, contains),
                        ilike_contains(Member.profile_data["area"].astext, contains),
                    ),
                )
                .correlate(SocialGroup)
                .exists()
            )
            conditions.append(member_match)
        if is_valid_uuid(term):
            conditions.append(SocialGroup.id == uuid.UUID(term))
        return or_(*conditions)

    async def search(
        self,
        query: str,
        group_id=None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[SocialGroup]:
        clean_q = query.strip()
        escaped, prefix, contains, word_prefix = like_patterns(clean_q)
        conds = [
            ilike_contains(SocialGroup.name, contains),
            ilike_contains(SocialGroup.name_hi, contains),
            ilike_contains(SocialGroup.group_id, contains),
            ilike_contains(SocialGroup.city, contains),
            ilike_contains(SocialGroup.state, contains),
            ilike_prefix(cast(SocialGroup.id, String), prefix),
        ]
        if is_valid_uuid(clean_q):
            conds.append(SocialGroup.id == uuid.UUID(clean_q))

        rank_expr = case(
            (ilike_exact(SocialGroup.name, escaped), 1),
            (ilike_exact(SocialGroup.group_id, escaped), 1),
            (ilike_prefix(SocialGroup.name, prefix), 2),
            (ilike_prefix(SocialGroup.group_id, prefix), 2),
            (ilike_word_prefix(SocialGroup.name, word_prefix), 3),
            (ilike_prefix(SocialGroup.city, prefix), 4),
            (ilike_contains(SocialGroup.name, contains), 5),
            else_=10,
        )
        stmt = select(SocialGroup).where(
            SocialGroup.is_deleted.is_(False),
            or_(*conds),
        )
        # Scope must narrow a search as well as a listing, otherwise searching by
        # name leaks groups the caller is not allowed to see.
        if group_id is not None:
            stmt = stmt.where(SocialGroup.id == group_id)
        stmt = (
            stmt.order_by(rank_expr.asc(), SocialGroup.name.asc())
            .limit(limit)
            .offset(offset)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def search_detailed(
        self,
        query: str,
        group_id=None,
        status: str | None = None,
        location: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[tuple[SocialGroup, str | None, int]], int]:
        """Keyword search across a group's own fields, its location and members.

        A group matches when the keyword appears in its name/code/description/contact
        details, in its linked location, or in any of its members. Natural ranking
        prioritizes exact/prefix/word-start matches on group name, code, and city.
        """
        clean_q = query.strip()
        escaped, prefix, contains, word_prefix = like_patterns(clean_q)
        tokens = [t for t in clean_q.split() if t]

        single_needle_match = self._group_term_condition(clean_q, include_members=True)
        where_condition = combine_token_search(
            single_needle_match,
            tokens,
            lambda t: self._group_term_condition(t, include_members=True),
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
            .where(SocialGroup.is_deleted.is_(False), where_condition)
        )
        if group_id is not None:
            stmt = stmt.where(SocialGroup.id == group_id)
        if status is not None:
            stmt = stmt.where(SocialGroup.status == status)
        if location:
            _, _, location_needle, _ = like_patterns(location)
            stmt = stmt.where(
                or_(
                    ilike_contains(SocialGroup.city, location_needle),
                    ilike_contains(SocialGroup.state, location_needle),
                    SocialGroup.location_id.in_(
                        select(Location.id).where(
                            or_(
                                ilike_contains(Location.name, location_needle),
                                ilike_contains(Location.city, location_needle),
                                ilike_contains(Location.area, location_needle),
                                ilike_contains(Location.state, location_needle),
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

        rank_expr = case(
            (ilike_exact(SocialGroup.name, escaped), 1),
            (ilike_exact(SocialGroup.group_id, escaped), 1),
            (ilike_prefix(SocialGroup.name, prefix), 2),
            (ilike_prefix(SocialGroup.group_id, prefix), 2),
            (ilike_word_prefix(SocialGroup.name, word_prefix), 3),
            (ilike_prefix(SocialGroup.city, prefix), 4),
            (ilike_prefix(Location.city, prefix), 4),
            (ilike_prefix(Location.name, prefix), 5),
            (ilike_prefix(SocialGroup.state, prefix), 5),
            (ilike_contains(SocialGroup.name, contains), 6),
            (ilike_contains(SocialGroup.group_id, contains), 6),
            (ilike_contains(SocialGroup.city, contains), 7),
            (ilike_contains(Location.city, contains), 8),
            (ilike_prefix(cast(SocialGroup.id, String), prefix), 9),
            else_=20,
        )

        result = await self.session.execute(
            stmt.order_by(rank_expr.asc(), SocialGroup.name.asc())
            .limit(limit)
            .offset(offset)
        )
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

