"""Shared SQL search helpers for escaped ILIKE patterns, word-prefix ranking, and phone normalization."""

from __future__ import annotations

from typing import Callable

from sqlalchemy import and_, func, or_
from sqlalchemy.sql.elements import ColumnElement

from app.utils.helpers import escape_like, phone_digit_needles


def like_patterns(term: str) -> tuple[str, str, str, str]:
    """Return escaped (exact, prefix, contains, word_prefix) LIKE patterns."""
    escaped = escape_like(term)
    return escaped, f"{escaped}%", f"%{escaped}%", f"% {escaped}%"


def ilike_exact(col, escaped: str) -> ColumnElement[bool]:
    return col.ilike(escaped, escape="\\")


def ilike_prefix(col, prefix: str) -> ColumnElement[bool]:
    return col.ilike(prefix, escape="\\")


def ilike_word_prefix(col, word_prefix: str) -> ColumnElement[bool]:
    return col.ilike(word_prefix, escape="\\")


def ilike_contains(col, contains: str) -> ColumnElement[bool]:
    return col.ilike(contains, escape="\\")


def phone_match_conditions(col, term: str) -> list[ColumnElement[bool]]:
    """Match a phone column against raw text and normalized digits (ignoring spaces, dashes, +91)."""
    _, _, contains, _ = like_patterns(term)
    conds: list[ColumnElement[bool]] = [ilike_contains(col, contains)]
    needles = phone_digit_needles(term)
    if needles:
        cleaned_col = func.regexp_replace(func.coalesce(col, ""), r"[^0-9]", "", "g")
        for digits in needles:
            conds.append(cleaned_col.ilike(f"%{digits}%"))
    return conds


def phone_prefix_conditions(col, term: str) -> list[ColumnElement[bool]]:
    """Prefix match for phone columns (both raw and normalized digits)."""
    _, prefix, _, _ = like_patterns(term)
    conds: list[ColumnElement[bool]] = [ilike_prefix(col, prefix)]
    needles = phone_digit_needles(term)
    if needles:
        cleaned_col = func.regexp_replace(func.coalesce(col, ""), r"[^0-9]", "", "g")
        for digits in needles:
            conds.append(cleaned_col.ilike(f"{digits}%"))
    return conds


def combine_token_search(
    single_match: ColumnElement[bool],
    tokens: list[str],
    token_clause_fn: Callable[[str], ColumnElement[bool]],
) -> ColumnElement[bool]:
    """Combine full-phrase match with multi-token AND matching."""
    if len(tokens) <= 1:
        return single_match
    return or_(single_match, and_(*(token_clause_fn(t) for t in tokens)))
