from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Select, String, and_, case, cast, func, or_, select
from sqlalchemy.orm import aliased

from app.core.constants import EventTimeFrame, EventType
from app.models.event import Event
from app.models.event_group import EventGroup
from app.models.group import SocialGroup
from app.models.location import Location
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


class EventRepository(BaseRepository[Event]):
    model = Event

    async def get_by_id(self, instance_id: UUID) -> Event | None:
        """Fetch a live event.

        A deleted event is gone as far as the API is concerned, so the soft
        delete flag is part of the lookup rather than something the caller has
        to remember to check.
        """
        result = await self.session.execute(
            select(Event).where(
                Event.id == instance_id,
                Event.is_deleted.is_(False),
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _event_term_condition(term: str):
        _, prefix, contains, _ = like_patterns(term)
        loc_sub = aliased(Location)
        location_match = Event.location_id.in_(
            select(loc_sub.id).where(
                or_(
                    contains_variants(loc_sub.name, term),
                    contains_variants(loc_sub.name_hi, term),
                    contains_variants(loc_sub.city, term),
                    contains_variants(loc_sub.area, term),
                    contains_variants(loc_sub.state, term),
                    contains_variants(loc_sub.search_latin, term),
                )
            )
        )
        group_match = or_(
            Event.group_id.in_(
                select(SocialGroup.id).where(
                    SocialGroup.is_deleted.is_(False),
                    or_(
                        contains_variants(SocialGroup.name, term),
                        contains_variants(SocialGroup.name_hi, term),
                        contains_variants(SocialGroup.city, term),
                        ilike_contains(SocialGroup.group_id, contains),
                    ),
                )
            ),
            Event.event_groups.any(
                EventGroup.group.has(
                    and_(
                        SocialGroup.is_deleted.is_(False),
                        or_(
                            contains_variants(SocialGroup.name, term),
                            contains_variants(SocialGroup.name_hi, term),
                            contains_variants(SocialGroup.city, term),
                            ilike_contains(SocialGroup.group_id, contains),
                        ),
                    )
                )
            ),
        )
        conds = [
            contains_variants(Event.title, term),
            contains_variants(Event.title_hi, term),
            contains_variants(Event.description, term),
            contains_variants(Event.description_hi, term),
            contains_variants(Event.venue_name, term),
            contains_variants(Event.venue_name_hi, term),
            contains_variants(Event.venue_address, term),
            contains_variants(Event.event_type, term),
            contains_variants(Event.event_type_other, term),
            contains_variants(Event.host_name, term),
            contains_variants(Event.search_latin, term),
            *phone_match_conditions(Event.host_contact_number, term, min_digits=3),
            ilike_prefix(cast(Event.id, String), prefix),
            location_match,
            group_match,
        ]
        ph_ev = phonetic_match_condition(Event.search_phonetic, term)
        if ph_ev is not None:
            conds.append(ph_ev)
        ph_loc = phonetic_match_condition(loc_sub.search_phonetic, term)
        if ph_loc is not None:
            conds.append(Event.location_id.in_(select(loc_sub.id).where(ph_loc)))
        if is_valid_uuid(term):
            conds.append(Event.id == UUID(term))
        return or_(*conds)

    @staticmethod
    def _event_token_score(term: str):
        loc_sub = aliased(Location)
        loc_prefix = Event.location_id.in_(
            select(loc_sub.id).where(
                or_(
                    prefix_variants(loc_sub.name, term),
                    prefix_variants(loc_sub.name_hi, term),
                    prefix_variants(loc_sub.city, term),
                )
            )
        )
        loc_word = Event.location_id.in_(
            select(loc_sub.id).where(
                or_(
                    word_start_variants(loc_sub.name, term),
                    word_start_variants(loc_sub.name_hi, term),
                    word_start_variants(loc_sub.city, term),
                )
            )
        )
        loc_sub_match = Event.location_id.in_(
            select(loc_sub.id).where(
                or_(
                    contains_variants(loc_sub.name, term),
                    contains_variants(loc_sub.name_hi, term),
                    contains_variants(loc_sub.city, term),
                    contains_variants(loc_sub.area, term),
                )
            )
        )
        shorter_title = 40 - func.least(func.length(func.coalesce(Event.title, "")), 40)

        cases = [
            # 1. title (EN & HI) prefix (+ shorter title & exact bonus)
            (
                or_(
                    exact_variants(Event.title, term),
                    exact_variants(Event.title_hi, term),
                ),
                11000 + shorter_title,
            ),
            (
                or_(
                    prefix_variants(Event.title, term),
                    prefix_variants(Event.title_hi, term),
                ),
                10000 + shorter_title,
            ),
            # 2. title (EN & HI) word-start
            (
                or_(
                    word_start_variants(Event.title, term),
                    word_start_variants(Event.title_hi, term),
                ),
                9000 + shorter_title,
            ),
            # 3. location / venue_name (EN & HI) prefix -> word-start
            (
                or_(
                    prefix_variants(Event.venue_name, term),
                    prefix_variants(Event.venue_name_hi, term),
                    prefix_variants(Event.venue_address, term),
                    loc_prefix,
                ),
                8200,
            ),
            (
                or_(
                    word_start_variants(Event.venue_name, term),
                    word_start_variants(Event.venue_name_hi, term),
                    word_start_variants(Event.venue_address, term),
                    loc_word,
                ),
                8000,
            ),
            # 4. tag / event_type prefix -> word-start
            (
                or_(
                    prefix_variants(Event.event_type, term),
                    prefix_variants(Event.event_type_other, term),
                ),
                7200,
            ),
            (
                or_(
                    word_start_variants(Event.event_type, term),
                    word_start_variants(Event.event_type_other, term),
                ),
                7000,
            ),
            # 5. title substring
            (
                or_(
                    contains_variants(Event.title, term),
                    contains_variants(Event.title_hi, term),
                ),
                6000,
            ),
            # 6. location / venue_name substring
            (
                or_(
                    contains_variants(Event.venue_name, term),
                    contains_variants(Event.venue_name_hi, term),
                    contains_variants(Event.venue_address, term),
                    loc_sub_match,
                ),
                5000,
            ),
            # 7. tag / event_type substring (+ description / host / latin)
            (
                or_(
                    contains_variants(Event.event_type, term),
                    contains_variants(Event.event_type_other, term),
                ),
                4500,
            ),
            (
                or_(
                    contains_variants(Event.description, term),
                    contains_variants(Event.description_hi, term),
                    contains_variants(Event.host_name, term),
                    contains_variants(Event.search_latin, term),
                ),
                4000,
            ),
        ]
        # 8. Phonetic fallback on title, location (token len >= 3, phonetic len >= 2)
        ph_conds = []
        ph_ev = phonetic_match_condition(Event.search_phonetic, term)
        if ph_ev is not None:
            ph_conds.append(ph_ev)
        ph_loc = phonetic_match_condition(loc_sub.search_phonetic, term)
        if ph_loc is not None:
            ph_conds.append(Event.location_id.in_(select(loc_sub.id).where(ph_loc)))
        if ph_conds:
            cases.append((or_(*ph_conds), 2000))
        return case(*cases, else_=100)

    @classmethod
    def _build_search_expressions(cls, query: str):
        tokens = tokenize_search_query(query)
        if not tokens:
            return None, None
        clean_q = " ".join(tokens)
        where_cond = combine_token_search(
            cls._event_term_condition(clean_q),
            tokens,
            cls._event_term_condition,
        )
        rank_expr = sum((cls._event_token_score(t) for t in tokens[:6]), 0) + case(
            (exact_variants(Event.title, clean_q), 4000),
            (exact_variants(Event.title_hi, clean_q), 4000),
            (prefix_variants(Event.title, clean_q), 2000),
            else_=0,
        )
        return where_cond, rank_expr

    def _clauses(
        self,
        *,
        group_ids: set[UUID] | None,
        include_ungrouped: bool,
        time_frame: EventTimeFrame | None,
        event_type: EventType | None,
        search: str | None,
        now: datetime,
        window_end: datetime,
        public_only: bool = False,
    ) -> list:
        clauses: list[Any] = [Event.is_deleted.is_(False)]
        if group_ids is not None:
            group_match = or_(
                Event.group_id.in_(group_ids),
                Event.event_groups.any(EventGroup.group_id.in_(group_ids)),
            )
            if include_ungrouped:
                # An all-groups event has NO primary group AND NO event_groups links.
                ungrouped = and_(Event.group_id.is_(None), ~Event.event_groups.any())
                clauses.append(or_(group_match, ungrouped))
            else:
                clauses.append(group_match)
        elif not include_ungrouped:
            clauses.append(
                or_(Event.group_id.is_not(None), Event.event_groups.any())
            )
        if time_frame is not None:
            if time_frame is EventTimeFrame.PAST:
                clauses.append(Event.starts_at < now)
            elif time_frame is EventTimeFrame.UPCOMING:
                clauses.append(Event.starts_at >= now)
                clauses.append(Event.starts_at <= window_end)
            else:
                clauses.append(Event.starts_at > window_end)
        if event_type is not None:
            clauses.append(Event.event_type == event_type.value)
        if search:
            where_cond, _ = self._build_search_expressions(search)
            if where_cond is not None:
                clauses.append(where_cond)
        if public_only:
            clauses.append(Event.is_public.is_(True))
        return clauses

    async def search_detailed(
        self,
        query: str,
        *,
        group_ids: set[UUID] | None = None,
        include_ungrouped: bool = True,
        public_only: bool = False,
        status: str | None = None,
        location: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Event], int]:
        """Keyword search across event title, description, type, venue, host, and location."""
        where_cond, rank_expr = self._build_search_expressions(query)
        stmt = select(Event).where(Event.is_deleted.is_(False))
        if where_cond is not None:
            stmt = stmt.where(where_cond)
        if group_ids is not None:
            group_match = or_(
                Event.group_id.in_(group_ids),
                Event.event_groups.any(EventGroup.group_id.in_(group_ids)),
            )
            if include_ungrouped:
                ungrouped = and_(Event.group_id.is_(None), ~Event.event_groups.any())
                stmt = stmt.where(or_(group_match, ungrouped))
            else:
                stmt = stmt.where(group_match)
        elif not include_ungrouped:
            stmt = stmt.where(
                or_(Event.group_id.is_not(None), Event.event_groups.any())
            )
        if public_only:
            stmt = stmt.where(Event.is_public.is_(True))
        if status is not None:
            stmt = stmt.where(Event.status == status)
        if location:
            _, _, loc_needle, _ = like_patterns(location)
            stmt = stmt.where(
                or_(
                    contains_variants(Event.venue_name, location),
                    contains_variants(Event.venue_name_hi, location),
                    contains_variants(Event.venue_address, location),
                    ilike_contains(Event.venue_name, loc_needle),
                    Event.location_id.in_(
                        select(Location.id).where(
                            or_(
                                contains_variants(Location.name, location),
                                contains_variants(Location.city, location),
                                contains_variants(Location.area, location),
                                contains_variants(Location.state, location),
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
                rank_expr.desc(), Event.starts_at.desc(), Event.id.asc()
            )
        else:
            stmt = stmt.order_by(Event.starts_at.desc(), Event.id.asc())

        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all()), int(total)

    def _statement(
        self,
        *,
        group_ids: set[UUID] | None,
        include_ungrouped: bool = True,
        time_frame: EventTimeFrame | None,
        event_type: EventType | None,
        search: str | None,
        now: datetime,
        window_end: datetime,
        public_only: bool = False,
        order: str = "desc",
    ) -> Select:
        stmt = select(Event).where(
            *self._clauses(
                group_ids=group_ids,
                include_ungrouped=include_ungrouped,
                time_frame=time_frame,
                event_type=event_type,
                search=search,
                now=now,
                window_end=window_end,
                public_only=public_only,
            )
        )
        if search and search.strip():
            _, rank_expr = self._build_search_expressions(search)
            if rank_expr is not None:
                return stmt.order_by(
                    rank_expr.desc(), Event.starts_at.desc(), Event.id.asc()
                )
        ordering = Event.starts_at.asc() if order == "asc" else Event.starts_at.desc()
        return stmt.order_by(ordering, Event.id.asc())

    async def list_filtered(
        self,
        *,
        group_ids: set[UUID] | None = None,
        include_ungrouped: bool = True,
        time_frame: EventTimeFrame | None = None,
        event_type: EventType | None = None,
        search: str | None = None,
        now: datetime,
        window_end: datetime,
        public_only: bool = False,
        order: str = "desc",
        limit: int = 20,
        offset: int = 0,
    ) -> list[Event]:
        stmt = self._statement(
            group_ids=group_ids,
            include_ungrouped=include_ungrouped,
            time_frame=time_frame,
            event_type=event_type,
            search=search,
            now=now,
            window_end=window_end,
            public_only=public_only,
            order=order,
        )
        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all())

    async def count_filtered(
        self,
        *,
        group_ids: set[UUID] | None = None,
        include_ungrouped: bool = True,
        time_frame: EventTimeFrame | None = None,
        event_type: EventType | None = None,
        search: str | None = None,
        now: datetime,
        window_end: datetime,
        public_only: bool = False,
    ) -> int:
        stmt = select(func.count()).select_from(Event).where(
            *self._clauses(
                group_ids=group_ids,
                include_ungrouped=include_ungrouped,
                time_frame=time_frame,
                event_type=event_type,
                search=search,
                now=now,
                window_end=window_end,
                public_only=public_only,
            )
        )
        result = await self.session.execute(stmt)
        return int(result.scalar_one())
