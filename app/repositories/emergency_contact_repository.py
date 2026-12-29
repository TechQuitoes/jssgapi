from __future__ import annotations

from uuid import UUID

from sqlalchemy import case, func, or_, select

from app.models.emergency_contact import EmergencyContact
from app.repositories.base_repository import BaseRepository
from app.repositories.search_utils import (
    combine_token_search,
    contains_variants,
    ilike_contains,
    ilike_prefix,
    prefix_variants,
    word_start_variants,
)
from app.utils.helpers import escape_like
from app.utils.search_normalize import digits_only, is_phone_token, tokenize_search_query


class EmergencyContactRepository(BaseRepository[EmergencyContact]):
    model = EmergencyContact

    @staticmethod
    def _term_condition(term: str):
        clean = term.strip()
        digits = digits_only(clean)
        conds = [
            prefix_variants(EmergencyContact.title, clean),
            prefix_variants(EmergencyContact.title_hi, clean),
            word_start_variants(EmergencyContact.title, clean, extra_delims="()"),
            word_start_variants(EmergencyContact.title_hi, clean, extra_delims="()"),
        ]
        if digits and clean.isdigit():
            # Phone prefix match works from >= 1 digit
            conds.append(ilike_prefix(EmergencyContact.phone_digits, f"{escape_like(digits)}%"))
            conds.append(ilike_prefix(EmergencyContact.phone_number, f"{escape_like(digits)}%"))

        # Single-character tokens stop here (no mid-word / description noise)
        if len(clean) < 2:
            if is_phone_token(clean) and len(digits) >= 2:
                conds.append(
                    ilike_contains(EmergencyContact.phone_digits, f"%{escape_like(digits)}%")
                )
            return or_(*conds)

        # Length >= 2: allow phone substring (pure phone digits >= 2), title substring, and description
        if is_phone_token(clean) and len(digits) >= 2:
            conds.append(
                ilike_contains(EmergencyContact.phone_digits, f"%{escape_like(digits)}%")
            )
            conds.append(
                ilike_contains(EmergencyContact.phone_number, f"%{escape_like(digits)}%")
            )

        conds.extend(
            [
                contains_variants(EmergencyContact.title, clean),
                contains_variants(EmergencyContact.title_hi, clean),
                word_start_variants(EmergencyContact.description, clean, extra_delims="()"),
                word_start_variants(EmergencyContact.description_hi, clean, extra_delims="()"),
                contains_variants(EmergencyContact.description, clean),
                contains_variants(EmergencyContact.description_hi, clean),
            ]
        )
        return or_(*conds)

    @staticmethod
    def _token_score(term: str):
        clean = term.strip()
        digits = digits_only(clean)
        cases = [
            # 1. Prefix on EN title or HI title
            (
                or_(
                    prefix_variants(EmergencyContact.title, clean),
                    prefix_variants(EmergencyContact.title_hi, clean),
                ),
                10000,
            ),
        ]
        # 2. Prefix on phone_number digits (from 1 digit)
        if digits and clean.isdigit():
            cases.append(
                (
                    or_(
                        ilike_prefix(EmergencyContact.phone_digits, f"{escape_like(digits)}%"),
                        ilike_prefix(EmergencyContact.phone_number, f"{escape_like(digits)}%"),
                    ),
                    9000,
                )
            )
        # 3. Word-start on title or title_hi
        cases.append(
            (
                or_(
                    word_start_variants(EmergencyContact.title, clean, extra_delims="()"),
                    word_start_variants(EmergencyContact.title_hi, clean, extra_delims="()"),
                ),
                8000,
            )
        )
        # 4. Substring on phone_number digits (pure phone token len >= 2)
        if is_phone_token(clean) and len(digits) >= 2:
            cases.append(
                (
                    or_(
                        ilike_contains(EmergencyContact.phone_digits, f"%{escape_like(digits)}%"),
                        ilike_contains(EmergencyContact.phone_number, f"%{escape_like(digits)}%"),
                    ),
                    7000,
                )
            )
        # 5. Stop here for single-char tokens
        if len(clean) >= 2:
            cases.extend(
                [
                    # 6. Substring on title / title_hi
                    (
                        or_(
                            contains_variants(EmergencyContact.title, clean),
                            contains_variants(EmergencyContact.title_hi, clean),
                        ),
                        6000,
                    ),
                    # 7. Word-start on description / description_hi
                    (
                        or_(
                            word_start_variants(EmergencyContact.description, clean, extra_delims="()"),
                            word_start_variants(EmergencyContact.description_hi, clean, extra_delims="()"),
                        ),
                        5000,
                    ),
                    # 8. Substring on description / description_hi
                    (
                        or_(
                            contains_variants(EmergencyContact.description, clean),
                            contains_variants(EmergencyContact.description_hi, clean),
                        ),
                        4000,
                    ),
                ]
            )
        return case(*cases, else_=0)

    async def list_and_search(
        self,
        *,
        search: str | None = None,
        category: str | None = None,
        active_only: bool = True,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[EmergencyContact], int]:
        stmt = select(EmergencyContact)
        if active_only:
            stmt = stmt.where(EmergencyContact.is_active.is_(True))
        if category and category.strip() and category.strip().lower() != "all":
            stmt = stmt.where(
                func.lower(func.trim(EmergencyContact.category))
                == category.strip().lower()
            )

        tokens = tokenize_search_query(search)
        rank_expr = None
        if tokens:
            clean_q = " ".join(tokens)
            where_cond = combine_token_search(
                self._term_condition(clean_q), tokens, self._term_condition
            )
            stmt = stmt.where(where_cond)
            important_boost = case((EmergencyContact.is_important.is_(True), 200), else_=0)
            rank_expr = sum((self._token_score(t) for t in tokens[:6]), 0) + important_boost

        total = (
            await self.session.execute(
                select(func.count()).select_from(stmt.subquery())
            )
        ).scalar_one()

        idle_order = (
            EmergencyContact.is_important.desc(),
            EmergencyContact.sort_order.asc(),
            EmergencyContact.title.asc(),
            EmergencyContact.id.asc(),
        )
        if rank_expr is not None:
            stmt = stmt.order_by(rank_expr.desc(), *idle_order)
        else:
            stmt = stmt.order_by(*idle_order)

        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all()), int(total)

    async def get_by_id(self, contact_id: UUID) -> EmergencyContact | None:
        result = await self.session.execute(
            select(EmergencyContact).where(EmergencyContact.id == contact_id)
        )
        return result.scalar_one_or_none()
