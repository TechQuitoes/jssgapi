from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Select, String, and_, case, cast, func, or_, select

from app.core.constants import EventTimeFrame, EventType
from app.models.event import Event
from app.models.event_group import EventGroup
from app.models.group import SocialGroup
from app.models.location import Location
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
        location_match = Event.location_id.in_(
            select(Location.id).where(
                or_(
                    ilike_contains(Location.name, contains),
                    ilike_contains(Location.city, contains),
                    ilike_contains(Location.area, contains),
                    ilike_contains(Location.state, contains),
                )
            )
        )
        group_match = or_(
            Event.group_id.in_(
                select(SocialGroup.id).where(
                    SocialGroup.is_deleted.is_(False),
                    or_(
                        ilike_contains(SocialGroup.name, contains),
                        ilike_contains(SocialGroup.city, contains),
                        ilike_contains(SocialGroup.group_id, contains),
                    ),
                )
            ),
            Event.event_groups.any(
                EventGroup.group.has(
                    and_(
                        SocialGroup.is_deleted.is_(False),
                        or_(
                            ilike_contains(SocialGroup.name, contains),
                            ilike_contains(SocialGroup.city, contains),
                            ilike_contains(SocialGroup.group_id, contains),
                        ),
                    )
                )
            ),
        )
        conds = [
            ilike_contains(Event.title, contains),
            ilike_contains(Event.title_hi, contains),
            ilike_contains(Event.description, contains),
            ilike_contains(Event.venue_name, contains),
            ilike_contains(Event.venue_address, contains),
            ilike_contains(Event.event_type, contains),
            ilike_contains(Event.event_type_other, contains),
            ilike_contains(Event.host_name, contains),
            *phone_match_conditions(Event.host_contact_number, term),
            ilike_prefix(cast(Event.id, String), prefix),
            location_match,
            group_match,
        ]
        if is_valid_uuid(term):
            conds.append(Event.id == UUID(term))
        return or_(*conds)

    @classmethod
    def _build_search_expressions(cls, query: str):
        clean_q = query.strip()
        if not clean_q:
            return None, None
        escaped, prefix, contains, word_prefix = like_patterns(clean_q)
        tokens = [t for t in clean_q.split() if t]
        where_cond = combine_token_search(
            cls._event_term_condition(clean_q),
            tokens,
            cls._event_term_condition,
        )
        rank_expr = case(
            (ilike_exact(Event.title, escaped), 1),
            (ilike_prefix(Event.title, prefix), 2),
            (ilike_word_prefix(Event.title, word_prefix), 3),
            (ilike_prefix(Event.venue_name, prefix), 4),
            (ilike_prefix(Event.event_type, prefix), 5),
            (ilike_prefix(Event.event_type_other, prefix), 5),
            (ilike_prefix(Event.host_name, prefix), 6),
            (ilike_contains(Event.title, contains), 7),
            (ilike_contains(Event.venue_name, contains), 8),
            (ilike_contains(Event.venue_address, contains), 9),
            (ilike_contains(Event.host_name, contains), 10),
            else_=20,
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
                # An all-groups event has group_id IS NULL (or no group selection).
                ungrouped = or_(Event.group_id.is_(None), ~Event.event_groups.any())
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
                ungrouped = or_(Event.group_id.is_(None), ~Event.event_groups.any())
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
                    ilike_contains(Event.venue_name, loc_needle),
                    ilike_contains(Event.venue_address, loc_needle),
                    Event.location_id.in_(
                        select(Location.id).where(
                            or_(
                                ilike_contains(Location.name, loc_needle),
                                ilike_contains(Location.city, loc_needle),
                                ilike_contains(Location.area, loc_needle),
                                ilike_contains(Location.state, loc_needle),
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
            stmt = stmt.order_by(rank_expr.asc(), Event.starts_at.desc())
        else:
            stmt = stmt.order_by(Event.starts_at.desc())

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
        ordering = Event.starts_at.asc() if order == "asc" else Event.starts_at.desc()
        return stmt.order_by(ordering)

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
