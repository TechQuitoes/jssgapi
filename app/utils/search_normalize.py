"""Script-invariant Devanagari<->Latin transliteration, phonetic keys, and query normalization."""

from __future__ import annotations

import re
import unicodedata

from app.utils.helpers import sanitize_search_query

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_WORD_SPLIT_RE = re.compile(r"[\s,.\-_/]+")
_EMERGENCY_WORD_SPLIT_RE = re.compile(r"[\s,.\-_/()]+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]")
_NON_DIGITS_RE = re.compile(r"[^0-9]")
_PHONE_TOKEN_RE = re.compile(r"^[+\d\s().-]+$")

# Independent Devanagari vowels
_VOWELS: dict[str, str] = {
    "अ": "a",
    "आ": "aa",
    "इ": "i",
    "ई": "ee",
    "उ": "u",
    "ऊ": "oo",
    "ऋ": "ri",
    "ॠ": "ri",
    "ए": "e",
    "ऐ": "ai",
    "ओ": "o",
    "औ": "au",
    "ऑ": "o",
    "ॲ": "a",
    "ऍ": "e",
}

# Dependent vowel signs (matras)
_MATRAS: dict[str, str] = {
    "ा": "a",
    "ि": "i",
    "ी": "ee",
    "ु": "u",
    "ू": "oo",
    "ृ": "ri",
    "ॄ": "ri",
    "े": "e",
    "ै": "ai",
    "ो": "o",
    "ौ": "au",
    "ॉ": "o",
    "ॅ": "e",
}

# Consonants (including precomposed nukta consonants)
_CONSONANTS: dict[str, str] = {
    "क": "k",
    "ख": "kh",
    "ग": "g",
    "घ": "gh",
    "ङ": "ng",
    "च": "ch",
    "छ": "chh",
    "ज": "j",
    "झ": "jh",
    "ञ": "ny",
    "ट": "t",
    "ठ": "th",
    "ड": "d",
    "ढ": "dh",
    "ण": "n",
    "त": "t",
    "थ": "th",
    "द": "d",
    "ध": "dh",
    "न": "n",
    "ऩ": "n",
    "प": "p",
    "फ": "ph",
    "ब": "b",
    "भ": "bh",
    "म": "m",
    "य": "y",
    "र": "r",
    "ऱ": "r",
    "ल": "l",
    "ळ": "l",
    "व": "v",
    "श": "sh",
    "ष": "sh",
    "स": "s",
    "ह": "h",
    # Nukta forms
    "क़": "k",
    "ख़": "kh",
    "ग़": "g",
    "ज़": "z",
    "ड़": "d",
    "ढ़": "dh",
    "फ़": "f",
    "य़": "y",
}

_NUKTA_BASE_MAP: dict[str, str] = {
    "क": "k",
    "ख": "kh",
    "ग": "g",
    "ज": "z",
    "ड": "d",
    "ढ": "dh",
    "फ": "f",
    "य": "y",
}

_DEVANAGARI_DIGITS: dict[str, str] = {
    "०": "0",
    "१": "1",
    "२": "2",
    "३": "3",
    "४": "4",
    "५": "5",
    "६": "6",
    "७": "7",
    "८": "8",
    "९": "9",
}

_LABIAL_CONSONANTS = frozenset({"प", "फ", "ब", "भ", "म"})
_VIRAMA = "्"
_NUKTA = "़"
_ANUSVARA = "ं"
_CHANDRABINDU = "ँ"
_VISARGA = "ः"

# Common ligature shortcuts for cleaner Romanization
_SPECIAL_LIGATURES: dict[str, str] = {
    "क्ष": "ksh",
    "त्र": "tr",
    "ज्ञ": "gy",
    "श्र": "shr",
}


def contains_devanagari(text: str | None) -> bool:
    return bool(text and _DEVANAGARI_RE.search(text))


def compact_alnum(text: str | None) -> str:
    """Strip non-alphanumeric characters and lowercase (for Member ID compact match)."""
    if not text:
        return ""
    return _NON_ALNUM_RE.sub("", text.lower())


def digits_only(text: str | None) -> str:
    """Strip all non-digit characters."""
    if not text:
        return ""
    return _NON_DIGITS_RE.sub("", text)


def is_phone_token(text: str | None) -> bool:
    """True only when ``text`` is purely phone-like (digits & phone separators, NO letters)."""
    if not text:
        return False
    stripped = text.strip()
    if not stripped or not _PHONE_TOKEN_RE.fullmatch(stripped):
        return False
    return any(ch.isdigit() for ch in stripped)


def split_words(text: str | None, *, include_parens: bool = False) -> list[str]:
    """Split text on word boundaries ``[\\s,.\\-_/]+`` (or with ``()``)."""
    if not text:
        return []
    splitter = _EMERGENCY_WORD_SPLIT_RE if include_parens else _WORD_SPLIT_RE
    return [w for w in splitter.split(text.strip()) if w]


def normalize_word_boundaries(text: str | None, *, include_parens: bool = False) -> str:
    """Replace word-boundary punctuation with single spaces for uniform word-start SQL checks."""
    if not text:
        return ""
    return " ".join(split_words(text, include_parens=include_parens))


def tokenize_search_query(query: str | None) -> list[str]:
    """Sanitize and split search query into non-empty whitespace-delimited tokens (max 200 chars)."""
    if not query:
        return []
    cleaned = sanitize_search_query(query)
    if not cleaned:
        return []
    return [tok for tok in cleaned.split() if tok]


def _transliterate_devanagari_word(word: str) -> str:
    """Transliterate a single Devanagari word into lowercase Latin with smart schwa handling."""
    out: list[str] = []
    n = len(word)
    i = 0

    while i < n:
        ch = word[i]

        if ch in _DEVANAGARI_DIGITS:
            out.append(_DEVANAGARI_DIGITS[ch])
            i += 1
            continue

        if ch in _VOWELS:
            out.append(_VOWELS[ch])
            i += 1
            continue

        if ch == _ANUSVARA:
            nxt = word[i + 1] if i + 1 < n else ""
            out.append("m" if nxt in _LABIAL_CONSONANTS else "n")
            i += 1
            continue

        if ch == _CHANDRABINDU:
            out.append("n")
            i += 1
            continue

        if ch == _VISARGA:
            out.append("h")
            i += 1
            continue

        if ch in _MATRAS or ch == _VIRAMA or ch == _NUKTA:
            i += 1
            continue

        # Check 3-char conjunct ligature like क्ष, त्र, ज्ञ, श्र
        matched_ligature = False
        if i + 2 < n and word[i + 1] == _VIRAMA:
            pair = word[i] + _VIRAMA + word[i + 2]
            if pair in _SPECIAL_LIGATURES:
                base = _SPECIAL_LIGATURES[pair]
                i += 3
                nxt = word[i] if i < n else ""
                if nxt == _VIRAMA:
                    out.append(base)
                    i += 1
                elif nxt in _MATRAS:
                    out.append(base + _MATRAS[nxt])
                    i += 1
                else:
                    # Add inherent 'a' unless final consonant of multi-char word
                    is_word_end = i >= n
                    has_prev = len(out) > 0
                    if not (is_word_end and has_prev):
                        out.append(base + "a")
                    else:
                        out.append(base)
                matched_ligature = True
        if matched_ligature:
            continue

        if ch in _CONSONANTS:
            base = _CONSONANTS[ch]
            i += 1
            # Handle decomposed nukta after base consonant
            if i < n and word[i] == _NUKTA:
                base = _NUKTA_BASE_MAP.get(ch, base)
                i += 1

            nxt = word[i] if i < n else ""
            if nxt == _VIRAMA:
                out.append(base)
                i += 1
            elif nxt in _MATRAS:
                out.append(base + _MATRAS[nxt])
                i += 1
            else:
                # Word-final schwa deletion when word already has preceding syllables,
                # unless it's a single-consonant word or ends with anusvara-preceded cluster.
                is_word_end = i >= n
                has_prev = len(out) > 0
                if not (is_word_end and has_prev):
                    out.append(base + "a")
                else:
                    out.append(base)
            continue

        # Fallback: keep ASCII letters/digits
        if ch.isascii() and (ch.isalnum() or ch in "@.+-_/"):
            out.append(ch.lower())
        i += 1

    return "".join(out)


def devanagari_to_latin(text: str) -> str:
    """Convert Devanagari spans in text into normalized lowercase Latin."""
    if not text:
        return ""
    if not contains_devanagari(text):
        return " ".join(text.lower().split())

    parts: list[str] = []
    for chunk in re.split(r"([\s,.\-_/()]+)", text):
        if not chunk:
            continue
        if re.fullmatch(r"[\s,.\-_/()]+", chunk):
            parts.append(" ")
        elif contains_devanagari(chunk):
            parts.append(_transliterate_devanagari_word(chunk))
        else:
            parts.append(chunk.lower())
    return " ".join("".join(parts).split())


def devanagari_to_latin_variants(text: str) -> list[str]:
    """Return primary and common Romanization variants for a Devanagari query token."""
    primary = devanagari_to_latin(text)
    if not primary:
        return []
    variants: list[str] = [primary]

    # Common Indian Romanization equivalences (e.g., aa->a, ee->i, oo->u, au->o, ph->f, v->w)
    collapsed = (
        primary.replace("aa", "a")
        .replace("ee", "i")
        .replace("oo", "u")
        .replace("chh", "ch")
    )
    if collapsed != primary:
        variants.append(collapsed)

    if "au" in primary:
        au_o = primary.replace("au", "o")
        variants.append(au_o)
        if not au_o.endswith("e") and len(au_o) >= 4:
            variants.append(au_o + "e")
    if "o" in primary and not primary.endswith("e") and len(primary) >= 4:
        variants.append(primary + "e")
    if "ph" in primary:
        variants.append(primary.replace("ph", "f"))
    if "v" in primary:
        variants.append(primary.replace("v", "w"))
    if "gy" in primary:
        variants.append(primary.replace("gy", "jn"))
    # Handle common "सिंह" -> "singh" as well as "sinh"
    if primary.endswith("nh"):
        variants.append(primary[:-1] + "gh")
    elif primary.endswith("snh") or "inh" in primary:
        variants.append(primary.replace("inh", "ingh"))

    # If single Devanagari consonant without matra (e.g. "स"), also include bare consonant "s"
    stripped = text.strip()
    if len(stripped) == 1 and stripped in _CONSONANTS and primary.endswith("a"):
        bare = primary[:-1]
        if bare:
            variants.append(bare)

    return list(dict.fromkeys(v for v in variants if v))


def to_search_latin(text: str | None) -> str:
    """Produce space-normalized lowercase Latin search text for mixed EN/HI input."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text)
    # Replace boundary punctuation with spaces so word-prefix matches work uniformly
    spaced = normalize_word_boundaries(norm)
    latin = devanagari_to_latin(spaced)
    if not latin:
        return ""
    # Also include collapsed vowel variant when Devanagari produced long vowels (ee/oo/aa)
    # so both "mahavir" and "mahaveer" match seamlessly.
    tokens = latin.split()
    expanded: list[str] = []
    for tok in tokens:
        expanded.append(tok)
        if contains_devanagari(norm):
            for alt in devanagari_to_latin_variants(tok) if contains_devanagari(tok) else []:
                if alt not in expanded:
                    expanded.append(alt)
    return " ".join(expanded)


def build_search_latin_text(*parts: str | None) -> str:
    """Combine multiple EN/HI strings into deduplicated, normalized Latin search text."""
    seen: list[str] = []
    seen_set: set[str] = set()
    for part in parts:
        if not part:
            continue
        raw = unicodedata.normalize("NFKC", str(part)).strip()
        if not raw:
            continue
        # Convert word boundaries to spaces
        spaced = normalize_word_boundaries(raw)
        if contains_devanagari(spaced):
            for word in spaced.split():
                if contains_devanagari(word):
                    for variant in devanagari_to_latin_variants(word):
                        if variant and variant not in seen_set:
                            seen_set.add(variant)
                            seen.append(variant)
                else:
                    lw = word.lower()
                    if lw not in seen_set:
                        seen_set.add(lw)
                        seen.append(lw)
        else:
            for word in spaced.lower().split():
                if word and word not in seen_set:
                    seen_set.add(word)
                    seen.append(word)
    return " ".join(seen)


def phonetic_key(word: str | None) -> str:
    """Compute an Indian/English script-invariant phonetic key for a word.

    Examples:
      Naman / नमन / Numan -> nmn
      Indore / इंदौर / Indaur -> indr
      Sharma / Sarma / शर्मा -> srm
      Agrawal / Agarwal / अग्रवाल -> agrvl
      Choudhary / Chaudhari / चौधरी -> cdr
      Pradeep / Pradip / प्रदीप -> prdp
    """
    if not word:
        return ""
    latin = devanagari_to_latin(unicodedata.normalize("NFKC", word))
    alpha = re.sub(r"[^a-z]", "", latin)
    if not alpha:
        return ""

    # Strip silent trailing 'e' on longer words (e.g. indore -> indor)
    if len(alpha) > 3 and alpha.endswith("e") and not alpha.endswith("ee"):
        alpha = alpha[:-1]

    # Normalize multi-character phonetic clusters
    s = alpha
    s = s.replace("ksh", "ks").replace("gy", "g").replace("gn", "g")
    s = s.replace("chh", "C").replace("ch", "C")
    s = s.replace("sh", "s").replace("zh", "j")
    s = s.replace("ph", "f").replace("bh", "b").replace("gh", "g")
    s = s.replace("dh", "d").replace("th", "t").replace("kh", "k").replace("jh", "j")
    s = s.replace("aa", "a").replace("ee", "i").replace("oo", "u")
    s = s.replace("au", "o").replace("ou", "o").replace("ow", "o")
    s = s.replace("ai", "e").replace("ei", "e").replace("ey", "e").replace("ay", "e")

    # Single-character normalizations (keep 'C' placeholder for 'ch' distinct from 'c'->'k')
    mapped: list[str] = []
    for ch in s:
        if ch == "C":
            mapped.append("c")
        elif ch in ("c", "q"):
            mapped.append("k")
        elif ch == "w":
            mapped.append("v")
        elif ch == "z":
            mapped.append("j")
        elif ch == "x":
            mapped.append("ks")
        else:
            mapped.append(ch)
    norm = "".join(mapped)
    if not norm:
        return ""

    # Keep leading vowel (normalized) if word begins with a vowel, drop internal vowels & silent 'h'
    out: list[str] = []
    for idx, ch in enumerate(norm):
        if idx == 0:
            out.append(ch)
            continue
        if ch in ("a", "e", "i", "o", "u", "y", "h"):
            continue
        if not out or out[-1] != ch:
            out.append(ch)

    # Collapse adjacent duplicates from index 0->1 (e.g. 'aa' or 'll')
    deduped: list[str] = []
    for ch in out:
        if not deduped or deduped[-1] != ch:
            deduped.append(ch)
    return "".join(deduped)


def text_phonetic_keys(*parts: str | None) -> str:
    """Return space-padded phonetic keys (``' key1 key2 '``) for exact token lookup via ILIKE."""
    keys: list[str] = []
    seen: set[str] = set()
    for part in parts:
        if not part:
            continue
        for word in split_words(part, include_parens=True):
            if any(ch.isdigit() for ch in word):
                continue
            pkey = phonetic_key(word)
            if len(pkey) >= 2 and pkey not in seen:
                seen.add(pkey)
                keys.append(pkey)
    if not keys:
        return ""
    return f" {' '.join(keys)} "


def query_token_variants(token: str) -> list[str]:
    """Return search term variants for a single query token (original + Devanagari->Latin)."""
    clean = token.strip()
    if not clean:
        return []
    variants = [clean]
    if contains_devanagari(clean):
        for v in devanagari_to_latin_variants(clean):
            if v not in variants:
                variants.append(v)
    return variants


def query_token_phonetic(token: str) -> str | None:
    """Return phonetic key for a query token ONLY when ``len(token) >= 3``, ``len(key) >= 2``, and no digits."""
    clean = token.strip()
    if len(clean) < 3:
        return None
    # Never run phonetic fallback on tokens containing digits (IDs, codes, phones, mixed alphanumeric)
    if any(ch.isdigit() for ch in clean):
        return None
    key = phonetic_key(clean)
    if len(key) < 2:
        return None
    return key
