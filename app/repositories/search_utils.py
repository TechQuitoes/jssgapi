"""Shared SQL search helpers for escaped ILIKE patterns, word-boundary matching, phone/ID normalization, and phonetic fallback."""

from __future__ import annotations

import re
from typing import Callable

from sqlalchemy import and_, func, or_
from sqlalchemy.sql.elements import ColumnElement

from app.utils.helpers import escape_like, phone_digit_needles
from app.utils.search_normalize import (
    compact_alnum,
    digits_only,
    query_token_phonetic,
    query_token_variants,
)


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


def word_start_condition(
    col, term: str, *, extra_delims: str = ""
) -> ColumnElement[bool]:
    """Match ``term`` at the start of any word split on ``[\\s,.\\-_/<extra_delims>]+``."""
    escaped_rx = re.escape(term)
    # PostgreSQL POSIX ERE: start of string or any delimiter character followed by term
    pattern = f"(^|[\\s,.\\-_/{extra_delims}]){escaped_rx}"
    return col.op("~*")(pattern)


def prefix_variants(col, term: str) -> ColumnElement[bool]:
    """Prefix match across script variants (Devanagari<->Latin)."""
    variants = query_token_variants(term)
    conds = [ilike_prefix(col, f"{escape_like(v)}%") for v in variants]
    return conds[0] if len(conds) == 1 else or_(*conds)


def exact_variants(col, term: str) -> ColumnElement[bool]:
    """Exact match across script variants."""
    variants = query_token_variants(term)
    conds = [ilike_exact(col, escape_like(v)) for v in variants]
    return conds[0] if len(conds) == 1 else or_(*conds)


def word_start_variants(
    col, term: str, *, extra_delims: str = ""
) -> ColumnElement[bool]:
    """Word-start match across script variants."""
    variants = query_token_variants(term)
    conds = [word_start_condition(col, v, extra_delims=extra_delims) for v in variants]
    return conds[0] if len(conds) == 1 else or_(*conds)


def contains_variants(col, term: str) -> ColumnElement[bool]:
    """Substring match across script variants."""
    variants = query_token_variants(term)
    conds = [ilike_contains(col, f"%{escape_like(v)}%") for v in variants]
    return conds[0] if len(conds) == 1 else or_(*conds)


def phone_match_conditions(
    col, term: str, *, min_digits: int = 3
) -> list[ColumnElement[bool]]:
    """Match a phone column against raw text and normalized digits (ignoring spaces, dashes, +91).

    Requires at least ``min_digits`` digits before running normalized-digit matching so
    1-2 character text/number searches stay clean.
    """
    _, _, contains, _ = like_patterns(term)
    stripped = term.strip()
    digits = digits_only(stripped)
    is_phone_fragment = bool(re.fullmatch(r"[+\d\s().-]+", stripped)) if stripped else False
    conds: list[ColumnElement[bool]] = []
    if is_phone_fragment and len(digits) < min_digits:
        return []
    if not is_phone_fragment:
        conds.append(ilike_contains(col, contains))
    if len(digits) >= min_digits:
        conds.append(ilike_contains(col, contains))
        needles = phone_digit_needles(term) or [digits]
        cleaned_col = func.regexp_replace(func.coalesce(col, ""), r"[^0-9]", "", "g")
        for needle in needles:
            if len(needle) >= min_digits:
                conds.append(cleaned_col.ilike(f"%{needle}%"))
    return list(dict.fromkeys(conds))


def phone_prefix_conditions(
    col, term: str, *, min_digits: int = 3
) -> list[ColumnElement[bool]]:
    """Prefix match for phone columns (both raw and normalized digits)."""
    digits = digits_only(term)
    if len(digits) < min_digits:
        return []
    _, prefix, _, _ = like_patterns(term)
    conds: list[ColumnElement[bool]] = [ilike_prefix(col, prefix)]
    needles = phone_digit_needles(term) or [digits]
    cleaned_col = func.regexp_replace(func.coalesce(col, ""), r"[^0-9]", "", "g")
    for needle in needles:
        if len(needle) >= min_digits:
            conds.append(cleaned_col.ilike(f"{needle}%"))
    return conds


def compact_id_condition(
    col, term: str, *, precomputed_col=None, min_len: int = 2
) -> ColumnElement[bool] | None:
    """Alphanumeric-stripped match (e.g. 'mp09001' matches 'MP-09-001-001') when len >= min_len."""
    compact = compact_alnum(term)
    if len(compact) < min_len:
        return None
    escaped_compact = escape_like(compact)
    conds = []
    if precomputed_col is not None:
        conds.append(ilike_contains(precomputed_col, f"%{escaped_compact}%"))
    cleaned_col = func.regexp_replace(
        func.lower(func.coalesce(col, "")), r"[^a-z0-9]", "", "g"
    )
    conds.append(cleaned_col.ilike(f"%{escaped_compact}%", escape="\\"))
    return conds[0] if len(conds) == 1 else or_(*conds)


def phonetic_match_condition(phonetic_col, token: str) -> ColumnElement[bool] | None:
    """Space-delimited phonetic token match when ``len(token) >= 3`` and ``len(key) >= 2``."""
    pkey = query_token_phonetic(token)
    if not pkey:
        return None
    return phonetic_col.ilike(f"% {escape_like(pkey)} %", escape="\\")


def combine_token_search(
    single_match: ColumnElement[bool],
    tokens: list[str],
    token_clause_fn: Callable[[str], ColumnElement[bool]],
) -> ColumnElement[bool]:
    """Combine full-phrase match with multi-token AND matching."""
    if len(tokens) <= 1:
        return single_match
    return or_(single_match, and_(*(token_clause_fn(t) for t in tokens)))
