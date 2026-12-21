from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from threading import Lock
from typing import Any, Dict, Iterable, Optional, Tuple

import httpx
from sqlalchemy import inspect as sa_inspect

from app.config import get_settings
from app.core.exceptions import BadRequestException, ServiceUnavailableException

logger = logging.getLogger(__name__)

DEFAULT_MAX_LENGTH = 5000
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_CACHE_SIZE = 512
SUPPORTED_LANGUAGES = {"en", "hi"}


@dataclass(frozen=True)
class TranslationResult:
    original_text: str
    translated_text: str
    source_language: str
    target_language: str
    detected_language: Optional[str] = None


class TranslationCache:
    def __init__(self, max_size: int = DEFAULT_CACHE_SIZE):
        self._max_size = max_size
        self._cache: Dict[Tuple[str, str, str, Optional[str]], Tuple[float, TranslationResult]] = {}
        self._lock = Lock()

    def _cleanup(self, now: float) -> None:
        # Simple FIFO-ish cleanup by removing oldest entries when over size
        if len(self._cache) <= self._max_size:
            return
        # Sort by timestamp
        items = sorted(self._cache.items(), key=lambda x: x[1][0])
        to_remove = len(self._cache) - self._max_size
        for key, _ in items[:to_remove]:
            self._cache.pop(key, None)

    def get(self, key: Tuple[str, str, str, Optional[str]]) -> Optional[TranslationResult]:
        with self._lock:
            entry = self._cache.get(key)
            if not entry:
                return None
            return entry[1]

    def set(self, key: Tuple[str, str, str, Optional[str]], result: TranslationResult) -> None:
        with self._lock:
            now = time.time()
            self._cache[key] = (now, result)
            self._cleanup(now)


_cache = TranslationCache()


# ---------------------------------------------------------------------------
# Azure Translator (Microsoft) — Free F0: 2 million characters/month
# ---------------------------------------------------------------------------

def _translate_via_azure(
    text: str,
    target_language: str,
    source_language: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> TranslationResult:
    """Translate *text* using the Microsoft Azure Translator REST API.

    Uses the ``httpx`` client that is already a project dependency so no new
    packages are required.  The Free (F0) tier allows 2 million characters per
    month at zero cost, which is more than enough for this project.
    """
    settings = get_settings()
    key = (settings.azure_translator_key or "").strip()
    region = (settings.azure_translator_region or "").strip()
    endpoint = (settings.azure_translator_endpoint or "https://api.cognitive.microsofttranslator.com").rstrip("/")

    if not key:
        raise ServiceUnavailableException("AZURE_TRANSLATOR_KEY is not configured")
    if not region:
        raise ServiceUnavailableException("AZURE_TRANSLATOR_REGION is not configured")

    url = f"{endpoint}/translate"
    params: Dict[str, Any] = {
        "api-version": "3.0",
        "to": target_language,
    }
    if source_language:
        params["from"] = source_language

    headers = {
        "Ocp-Apim-Subscription-Key": key,
        "Ocp-Apim-Subscription-Region": region,
        "Content-Type": "application/json",
    }
    body = [{"text": text}]

    try:
        response = httpx.post(url, params=params, headers=headers, json=body, timeout=timeout)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        logger.warning("Azure Translator API returned HTTP %s: %s", exc.response.status_code, exc.response.text)
        raise ServiceUnavailableException("Azure Translation service failed to translate the text") from exc
    except Exception as exc:
        logger.warning("Azure Translator API call failed: %s", exc)
        raise ServiceUnavailableException("Azure Translation service is unavailable") from exc

    data = response.json()
    if not data or not data[0].get("translations"):
        raise ServiceUnavailableException("Azure Translation service returned no results")

    translated_text = data[0]["translations"][0]["text"]
    detected_language: Optional[str] = None
    detected_raw = data[0].get("detectedLanguage", {})
    if detected_raw:
        detected_language = detected_raw.get("language") or None

    src_lang = source_language or detected_language or ""

    return TranslationResult(
        original_text=text,
        translated_text=translated_text,
        source_language=src_lang,
        target_language=target_language,
        detected_language=detected_language,
    )


# ---------------------------------------------------------------------------
# Google Cloud Translation — legacy provider (kept intact, used as fallback)
# ---------------------------------------------------------------------------

def _get_credentials_from_inline(raw: str):
    from google.oauth2 import service_account

    try:
        # strict=False tolerates raw control characters (e.g. literal newlines)
        # that appear when the key is pasted multi-line into an env var. Without
        # it a multi-line paste is rejected as invalid JSON and the failure is
        # reported as "not configured", which hides the real cause.
        payload = json.loads(raw, strict=False)
    except json.JSONDecodeError as exc:
        raise ServiceUnavailableException(
            "GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON"
        ) from exc
    private_key = payload.get("private_key")
    if isinstance(private_key, str) and "\\n" in private_key:
        payload["private_key"] = private_key.replace("\\n", "\n")
    missing = [k for k in ("type", "client_email", "private_key") if not payload.get(k)]
    if missing:
        raise ServiceUnavailableException("GOOGLE_SERVICE_ACCOUNT_JSON is missing required fields")
    return service_account.Credentials.from_service_account_info(payload)


def _get_credentials():
    settings = get_settings()
    inline = (settings.google_service_account_json or "").strip()
    if inline:
        return _get_credentials_from_inline(inline)

    # Serverless hosts have no key file on disk, so the JSON itself is sometimes
    # placed in GOOGLE_APPLICATION_CREDENTIALS. Accept it inline instead of
    # letting google.auth.default() fail trying to open it as a path.
    path = (settings.google_application_credentials or "").strip()
    if path.lstrip().startswith("{"):
        return _get_credentials_from_inline(path)

    try:
        import google.auth
        credentials, _ = google.auth.default()
        return credentials
    except Exception as exc:
        raise ServiceUnavailableException(
            "Google Cloud Translation credentials are not configured"
        ) from exc


def _make_client():
    from google.cloud import translate_v3 as translate

    credentials = _get_credentials()
    settings = get_settings()
    client_options = {}
    if settings.google_cloud_project:
        client_options["quota_project_id"] = settings.google_cloud_project

    return translate.TranslationServiceClient(credentials=credentials, client_options=client_options)


_client_lock = Lock()
_cached_client = None


def _get_translation_client():
    global _cached_client
    if _cached_client is not None:
        return _cached_client
    with _client_lock:
        if _cached_client is not None:
            return _cached_client
        _cached_client = _make_client()
        return _cached_client


def _translate_via_google(
    text: str,
    target_language: str,
    source_language: Optional[str] = None,
    project_id: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> TranslationResult:
    try:
        client = _get_translation_client()
    except ServiceUnavailableException:
        # Configuration problems already carry a specific, safe message.
        raise
    except Exception as exc:
        global _cached_client
        _cached_client = None
        logger.warning("Failed to initialize translation client: %s", exc)
        raise ServiceUnavailableException("Translation service is not configured")

    settings = get_settings()
    pid = project_id or settings.google_cloud_project
    if not pid:
        raise ServiceUnavailableException("GOOGLE_CLOUD_PROJECT is not configured")

    location = "global"
    parent = f"projects/{pid}/locations/{location}"

    request: Dict[str, Any] = {
        "parent": parent,
        "contents": [text],
        "target_language_code": target_language,
    }
    if source_language:
        request["source_language_code"] = source_language
    if timeout > 0:
        # The v3 client uses gRPC; timeouts can be set via call options in some cases,
        # but for simplicity we just rely on the service behavior; add a note conceptually.
        pass

    try:
        response = client.translate_text(request=request)
    except Exception as exc:
        logger.warning("Translation API call failed: %s", exc)
        raise ServiceUnavailableException("Translation service failed to translate the text")

    translations = response.translations
    if not translations:
        raise ServiceUnavailableException("Translation service returned no results")

    translated_text = translations[0].translated_text
    detected_language = getattr(translations[0], "detected_language_code", None) or source_language
    if hasattr(detected_language, '__str__') and not isinstance(detected_language, str):
        try:
            detected_language = str(detected_language)
        except Exception:
            detected_language = None
    if isinstance(detected_language, str) and detected_language == '':
        detected_language = source_language if source_language else None
    if source_language and isinstance(source_language, str) and source_language:
        pass  # ok

    if not isinstance(translated_text, str):
        translated_text = str(translated_text) if translated_text is not None else ""

    src_lang = source_language
    if not src_lang:
        src_lang = detected_language or ""

    return TranslationResult(
        original_text=text if isinstance(text, str) else str(text),
        translated_text=translated_text,
        source_language=src_lang if src_lang else "",
        target_language=target_language,
        detected_language=detected_language if isinstance(detected_language, str) and detected_language else None,
    )


# ---------------------------------------------------------------------------
# Public API — provider-aware dispatcher (used by the /translate endpoint and
# the backfill script)
# ---------------------------------------------------------------------------

def _translate_text(
    text: str,
    target_language: str,
    source_language: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> TranslationResult:
    """Route the translation request to the configured provider.

    ``TRANSLATION_PROVIDER=azure``  → Microsoft Azure Translator (default now)
    ``TRANSLATION_PROVIDER=google`` → Google Cloud Translation (legacy)

    Both providers return an identical :class:`TranslationResult`, so callers
    do not need to know which backend was used.
    """
    settings = get_settings()
    provider = (settings.translation_provider or "google").strip().lower()

    if provider == "azure":
        return _translate_via_azure(text, target_language, source_language, timeout)
    else:
        return _translate_via_google(text, target_language, source_language, timeout=timeout)


def translate_text(
    text: str,
    target_language: str,
    source_language: Optional[str] = None,
    max_length: int = DEFAULT_MAX_LENGTH,
) -> TranslationResult:
    if not text or not text.strip():
        raise BadRequestException("Text must not be empty")

    cleaned = text.strip()
    if len(cleaned) > max_length:
        raise BadRequestException(f"Text exceeds maximum length of {max_length} characters")

    target_language = target_language.lower().strip()
    if source_language:
        source_language = source_language.lower().strip()

    cache_key = (cleaned, source_language or "auto", target_language, None)
    cached = _cache.get(cache_key)
    if cached:
        return cached

    # Skip translation if same language (best effort)
    if source_language and source_language == target_language:
        result = TranslationResult(
            original_text=cleaned,
            translated_text=cleaned,
            source_language=source_language,
            target_language=target_language,
            detected_language=source_language,
        )
        _cache.set(cache_key, result)
        return result

    try:
        result = _translate_text(cleaned, target_language, source_language)
    except ServiceUnavailableException:
        # Re-raise as-is for API to handle appropriately
        raise

    _cache.set(cache_key, result)
    return result


# ---------------------------------------------------------------------------
# Auto-translation on DB writes (non-blocking, batched, fail-safe)
# ---------------------------------------------------------------------------

_LATIN_LETTER_RE = re.compile(r"[A-Za-z]")
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_AUTO_TRANSLATE_TIMEOUT = 4.0
_AZURE_BATCH_LIMIT = 100

_MODEL_HI_FIELDS_CACHE: dict[type, tuple[tuple[str, str, int | None], ...]] | None = None


def _get_model_hi_fields() -> dict[type, tuple[tuple[str, str, int | None], ...]]:
    """Return mapping of ORM model class -> ``((en_attr, hi_attr, max_len), ...)``."""
    global _MODEL_HI_FIELDS_CACHE
    if _MODEL_HI_FIELDS_CACHE is not None:
        return _MODEL_HI_FIELDS_CACHE

    from app.models.family import FamilyMember
    from app.models.group import SocialGroup
    from app.models.member import Member
    from app.models.professional import ProfessionalInformation

    _MODEL_HI_FIELDS_CACHE = {
        Member: (
            ("first_name", "first_name_hi", 200),
            ("middle_name", "middle_name_hi", 200),
            ("last_name", "last_name_hi", 200),
            ("address_line", "address_line_hi", None),
            ("occupation_summary", "occupation_summary_hi", None),
        ),
        SocialGroup: (
            ("name", "name_hi", 400),
            ("description", "description_hi", None),
            ("contact_name", "contact_name_hi", 400),
        ),
        FamilyMember: (
            ("name", "name_hi", 400),
            ("occupation", "occupation_hi", 400),
        ),
        ProfessionalInformation: (
            ("occupation", "occupation_hi", 400),
            ("company_name", "company_name_hi", 400),
            ("designation", "designation_hi", 400),
        ),
    }
    return _MODEL_HI_FIELDS_CACHE


def is_auto_translatable_model(model_cls: type) -> bool:
    """Return True when ``model_cls`` has ``*_hi`` translation columns."""
    return model_cls in _get_model_hi_fields()


def _should_auto_translate() -> bool:
    """Return True when automatic write-time translation should run."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    settings = get_settings()
    if not settings.auto_translate_on_write:
        return False
    provider = (settings.translation_provider or "google").strip().lower()
    if provider == "azure":
        return bool(
            (settings.azure_translator_key or "").strip()
            and (settings.azure_translator_region or "").strip()
        )
    return bool(settings.google_translate_enabled)


def _is_already_hindi(text: str) -> bool:
    """True if *text* contains Devanagari script and no Latin letters."""
    return bool(_DEVANAGARI_RE.search(text)) and not bool(_LATIN_LETTER_RE.search(text))


def _truncate_translated(text: str, max_length: int | None) -> str:
    if max_length is not None and len(text) > max_length:
        return text[:max_length]
    return text


async def _translate_batch_azure(
    texts: list[str],
    target_language: str = "hi",
    source_language: Optional[str] = "en",
    timeout: float = _AUTO_TRANSLATE_TIMEOUT,
) -> dict[str, str]:
    """Translate *texts* in batched Azure Translator HTTP calls."""
    settings = get_settings()
    key = (settings.azure_translator_key or "").strip()
    region = (settings.azure_translator_region or "").strip()
    endpoint = (
        settings.azure_translator_endpoint or "https://api.cognitive.microsofttranslator.com"
    ).rstrip("/")

    if not key or not region:
        return {}

    url = f"{endpoint}/translate"
    params: Dict[str, Any] = {"api-version": "3.0", "to": target_language}
    if source_language:
        params["from"] = source_language
    headers = {
        "Ocp-Apim-Subscription-Key": key,
        "Ocp-Apim-Subscription-Region": region,
        "Content-Type": "application/json",
    }

    out: dict[str, str] = {}
    async with httpx.AsyncClient(timeout=timeout) as client:
        for i in range(0, len(texts), _AZURE_BATCH_LIMIT):
            chunk = texts[i : i + _AZURE_BATCH_LIMIT]
            body = [{"text": item} for item in chunk]
            response = await client.post(url, params=params, headers=headers, json=body)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list):
                continue
            for src_text, item in zip(chunk, payload):
                translations = item.get("translations") if isinstance(item, dict) else None
                if translations and isinstance(translations, list):
                    translated = (translations[0].get("text") or "").strip()
                    if translated:
                        out[src_text] = translated
    return out


async def translate_texts_batch(
    texts: Iterable[str],
    target_language: str = "hi",
    source_language: Optional[str] = "en",
    timeout: float = _AUTO_TRANSLATE_TIMEOUT,
) -> dict[str, str]:
    """Best-effort async batch translation for write paths.

    Deduplicates inputs, serves hits from the in-memory cache, skips texts that
    are already written in Devanagari, and never raises if the external provider
    is unavailable or slow — returning whatever translations succeeded so callers
    can still persist the primary English data without error.
    """
    unique: list[str] = []
    seen: set[str] = set()
    for raw in texts:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        unique.append(cleaned)

    if not unique:
        return {}

    results: dict[str, str] = {}
    to_fetch: list[str] = []
    src_key = (source_language or "auto").lower().strip()
    tgt_key = target_language.lower().strip()

    for item in unique:
        if tgt_key == "hi" and _is_already_hindi(item):
            results[item] = item
            continue
        cached = _cache.get((item, src_key, tgt_key, None))
        if cached and cached.translated_text:
            results[item] = cached.translated_text
            continue
        to_fetch.append(item)

    if not to_fetch:
        return results

    settings = get_settings()
    provider = (settings.translation_provider or "google").strip().lower()

    try:
        if provider == "azure":
            fetched = await _translate_batch_azure(
                to_fetch,
                target_language=tgt_key,
                source_language=source_language,
                timeout=timeout,
            )
        else:
            fetched = {}
            for item in to_fetch:
                res = await asyncio.to_thread(
                    _translate_via_google, item, tgt_key, source_language, timeout=timeout
                )
                if res.translated_text:
                    fetched[item] = res.translated_text
    except Exception as exc:
        logger.warning("Auto-translation failed (continuing without Hindi update): %s", exc)
        return results

    for src_text, translated_text in fetched.items():
        results[src_text] = translated_text
        _cache.set(
            (src_text, src_key, tgt_key, None),
            TranslationResult(
                original_text=src_text,
                translated_text=translated_text,
                source_language=source_language or "",
                target_language=tgt_key,
                detected_language=source_language,
            ),
        )

    return results


async def auto_translate_entities(
    entities: Iterable[Any],
    *,
    is_new: bool = False,
) -> int:
    """Populate ``*_hi`` fields on pending/updated ORM entities in one batch.

    Only translates fields that:
    * have a non-empty English value, AND
    * either have an empty/``None`` ``*_hi`` value, OR had their English field
      modified without the caller also supplying a custom ``*_hi`` value.

    If an English field was explicitly cleared to empty/``None`` (without a
    manual ``*_hi`` change), the corresponding ``*_hi`` column is cleared too.

    Never raises: any provider error is logged and skipped so database writes
    always succeed.
    """
    entity_list = [e for e in entities if e is not None]
    if not entity_list:
        return 0

    registry = _get_model_hi_fields()
    pending_assignments: list[tuple[Any, str, str, int | None]] = []

    for entity in entity_list:
        field_defs = registry.get(type(entity))
        if not field_defs:
            continue

        insp = sa_inspect(entity)
        entity_is_new = is_new or insp.transient or insp.pending

        for en_attr, hi_attr, max_len in field_defs:
            en_val = getattr(entity, en_attr, None)
            hi_val = getattr(entity, hi_attr, None)
            en_clean = en_val.strip() if isinstance(en_val, str) else ""
            hi_clean = hi_val.strip() if isinstance(hi_val, str) else ""

            if entity_is_new:
                en_changed = bool(en_clean)
                hi_changed = bool(hi_clean)
            else:
                en_changed = insp.attrs[en_attr].history.has_changes()
                hi_changed = insp.attrs[hi_attr].history.has_changes()

            if not en_clean:
                if not entity_is_new and en_changed and not hi_changed and hi_val is not None:
                    setattr(entity, hi_attr, None)
                continue

            if hi_changed:
                continue

            if not hi_clean or en_changed:
                pending_assignments.append((entity, hi_attr, en_clean, max_len))

    if not pending_assignments or not _should_auto_translate():
        return 0

    translations = await translate_texts_batch(
        [item[2] for item in pending_assignments],
        target_language="hi",
        source_language="en",
    )
    if not translations:
        return 0

    updated_count = 0
    for entity, hi_attr, en_clean, max_len in pending_assignments:
        translated = translations.get(en_clean)
        if translated:
            setattr(entity, hi_attr, _truncate_translated(translated, max_len))
            updated_count += 1
    return updated_count


async def translate_member_update_dict(member: Any, assignments: dict[str, Any]) -> None:
    """Populate ``*_hi`` keys in a raw SQL ``UPDATE members`` assignments dict."""
    if not assignments or not _should_auto_translate():
        return

    field_defs = _get_model_hi_fields().get(type(member), ())
    to_translate: list[tuple[str, str, int | None]] = []

    for en_attr, hi_attr, max_len in field_defs:
        if en_attr not in assignments or hi_attr in assignments:
            continue
        new_val = assignments.get(en_attr)
        new_clean = new_val.strip() if isinstance(new_val, str) else ""
        if not new_clean:
            continue
        old_val = getattr(member, en_attr, None)
        old_clean = old_val.strip() if isinstance(old_val, str) else ""
        existing_hi = getattr(member, hi_attr, None)
        existing_hi_clean = existing_hi.strip() if isinstance(existing_hi, str) else ""
        if not existing_hi_clean or new_clean != old_clean:
            to_translate.append((hi_attr, new_clean, max_len))

    if not to_translate:
        return

    translations = await translate_texts_batch(
        [item[1] for item in to_translate],
        target_language="hi",
        source_language="en",
    )
    for hi_attr, en_clean, max_len in to_translate:
        translated = translations.get(en_clean)
        if translated:
            assignments[hi_attr] = _truncate_translated(translated, max_len)

