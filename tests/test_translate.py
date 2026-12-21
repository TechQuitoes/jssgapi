from __future__ import annotations

from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.main import app


# ---------------------------------------------------------------------------
# Helpers — mock _translate_via_azure so tests never hit the real network
# ---------------------------------------------------------------------------

def _azure_mock(translated_text: str, detected: str = "en"):
    """Return a mock that replaces ``_translate_via_azure`` in translate_service."""
    from app.services.translate_service import TranslationResult

    def _fake(text, target_language, source_language=None, timeout=10.0):
        return TranslationResult(
            original_text=text,
            translated_text=translated_text,
            source_language=source_language or detected,
            target_language=target_language,
            detected_language=detected,
        )

    return _fake


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_translate_en_to_hi():
    with patch(
        "app.services.translate_service._translate_via_azure",
        side_effect=_azure_mock("गेहूं एक महत्वपूर्ण फसल है।"),
    ), TestClient(app) as client:
        response = client.post(
            "/api/translate",
            json={"text": "Wheat is an important crop.", "target_language": "hi"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["originalText"] == "Wheat is an important crop."
    assert body["translatedText"] == "गेहूं एक महत्वपूर्ण फसल है।"
    assert body["targetLanguage"] == "hi"


def test_translate_hi_to_en():
    with patch(
        "app.services.translate_service._translate_via_azure",
        side_effect=_azure_mock("Wheat is an important crop.", detected="hi"),
    ), TestClient(app) as client:
        response = client.post(
            "/api/translate",
            json={
                "text": "गेहूं एक महत्वपूर्ण फसल है।",
                "target_language": "en",
                "source_language": "hi",
            },
        )
    assert response.status_code == 200
    body = response.json()
    assert body["targetLanguage"] == "en"


def test_translate_empty_input():
    with TestClient(app) as client:
        response = client.post("/api/translate", json={"text": "   ", "target_language": "hi"})
    assert response.status_code == 400


def test_translate_too_long():
    long_text = "a" * 5001
    with TestClient(app) as client:
        response = client.post("/api/translate", json={"text": long_text, "target_language": "hi"})
    assert response.status_code == 422  # pydantic validation catches > max_length


def test_translate_missing_config():
    """When the active provider raises ServiceUnavailableException, the API must return 503."""
    from app.services import translate_service

    def raise_exc(*args, **kwargs):
        raise translate_service.ServiceUnavailableException("Translation service is not configured")

    # Patch the internal dispatcher so it always raises, regardless of which
    # provider is configured.
    with patch(
        "app.services.translate_service._translate_text", side_effect=raise_exc
    ), TestClient(app) as client:
        response = client.post("/api/translate", json={"text": "Hello", "target_language": "hi"})
    assert response.status_code == 503


def test_translate_api_failure():
    """Any ServiceUnavailableException from the provider must surface as 503."""
    from app.services import translate_service

    def raise_exc(*args, **kwargs):
        raise translate_service.ServiceUnavailableException("Translation service failed")

    with patch(
        "app.services.translate_service._translate_text", side_effect=raise_exc
    ), TestClient(app) as client:
        response = client.post("/api/translate", json={"text": "Hello", "target_language": "hi"})
    assert response.status_code == 503


def test_existing_apis_unaffected():
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# Auto-translation on DB write paths (Member, Group, Family, Professional)
# ---------------------------------------------------------------------------

async def test_auto_translate_member_create_update_and_cache():
    from app.database import async_session_factory, engine
    from app.repositories.member_repository import MemberRepository
    from app.services import translate_service

    translate_service._cache._cache.clear()
    calls: list[list[str]] = []

    async def fake_batch(
        texts, target_language="hi", source_language="en", timeout=4.0
    ):
        calls.append(list(texts))
        mapping = {
            "Aarav": "आरव",
            "Mehta": "मेहता",
            "MG Road Indore": "एमजी रोड इंदौर",
            "Vihaan": "विहान",
        }
        return {t: mapping.get(t, f"{t}_hi") for t in texts}

    try:
        with (
            patch(
                "app.services.translate_service._should_auto_translate",
                return_value=True,
            ),
            patch(
                "app.services.translate_service._translate_batch_azure",
                side_effect=fake_batch,
            ),
        ):
            async with async_session_factory() as session:
                repo = MemberRepository(session)
                member = await repo.create(
                    first_name="Aarav",
                    last_name="Mehta",
                    address_line="MG Road Indore",
                )
                assert member.first_name_hi == "आरव"
                assert member.last_name_hi == "मेहता"
                assert member.address_line_hi == "एमजी रोड इंदौर"
                assert len(calls) == 1  # single batched call

                # Updating with identical values must NOT trigger another API call
                await repo.update(member, first_name="Aarav", last_name="Mehta")
                assert len(calls) == 1

                # Updating first_name to a new value re-translates only that field
                await repo.update(member, first_name="Vihaan")
                assert member.first_name_hi == "विहान"
                assert calls[-1] == ["Vihaan"]
                assert len(calls) == 2

                # Manual Hindi override must NOT be overwritten
                await repo.update(
                    member, first_name="Aarav", first_name_hi="आरव कस्टम"
                )
                assert member.first_name_hi == "आरव कस्टम"
                assert len(calls) == 2

                # Clearing English address clears address_line_hi too
                await repo.update(member, address_line=None)
                assert member.address_line_hi is None
                assert len(calls) == 2

                await session.rollback()
    finally:
        await engine.dispose()


async def test_auto_translate_skips_already_hindi_and_fail_safe():
    from app.database import async_session_factory, engine
    from app.repositories.group_repository import GroupRepository
    from app.services import translate_service

    translate_service._cache._cache.clear()
    calls: list[list[str]] = []

    async def failing_batch(
        texts, target_language="hi", source_language="en", timeout=4.0
    ):
        calls.append(list(texts))
        raise RuntimeError("Azure temporarily unreachable")

    try:
        with (
            patch(
                "app.services.translate_service._should_auto_translate",
                return_value=True,
            ),
            patch(
                "app.services.translate_service._translate_batch_azure",
                side_effect=failing_batch,
            ),
        ):
            async with async_session_factory() as session:
                repo = GroupRepository(session)

                # Pure Hindi input: copied straight to name_hi with ZERO API calls
                hindi_group = await repo.create(
                    name="जैन सोशल ग्रुप टेस्ट",
                    status="ACTIVE",
                    is_active=True,
                )
                assert hindi_group.name_hi == "जैन सोशल ग्रुप टेस्ट"
                assert len(calls) == 0

                # English input when Azure fails: DB write STILL succeeds safely
                en_group = await repo.create(
                    name="Test Fail Safe Group",
                    description="Community group",
                    status="ACTIVE",
                    is_active=True,
                )
                assert en_group.name == "Test Fail Safe Group"
                assert en_group.name_hi is None
                assert len(calls) == 1

                await session.rollback()
    finally:
        await engine.dispose()


async def test_auto_translate_profile_family_and_professional():
    from app.database import async_session_factory, engine
    from app.repositories.member_repository import MemberRepository
    from app.services import translate_service
    from app.services.profile_service import ProfileService

    translate_service._cache._cache.clear()

    async def fake_batch(
        texts, target_language="hi", source_language="en", timeout=4.0
    ):
        mapping = {
            "Rohan": "रोहन",
            "Jain": "जैन",
            "Priya Jain": "प्रिया जैन",
            "Software Engineer": "सॉफ्टवेयर इंजीनियर",
            "Acme Tech": "एक्मे टेक",
            "Director": "निदेशक",
        }
        return {t: mapping.get(t, f"{t}_hi") for t in texts}

    try:
        with (
            patch(
                "app.services.translate_service._should_auto_translate",
                return_value=True,
            ),
            patch(
                "app.services.translate_service._translate_batch_azure",
                side_effect=fake_batch,
            ),
        ):
            async with async_session_factory() as session:
                repo = MemberRepository(session)
                member = await repo.create(first_name="Rohan", last_name="Jain")
                member.family_members = []
                member.professional_info = []

                profiles = ProfileService(session)
                await profiles.apply_values(
                    member,
                    {
                        "spouse_name": "Priya Jain",
                        "member_occupation": "Software Engineer",
                        "company_name": "Acme Tech",
                        "group_designation": "Director",
                    },
                )

                assert member.occupation_summary_hi == "सॉफ्टवेयर इंजीनियर"
                assert len(member.family_members) == 1
                assert member.family_members[0].name_hi == "प्रिया जैन"
                assert len(member.professional_info) == 1
                assert (
                    member.professional_info[0].occupation_hi == "सॉफ्टवेयर इंजीनियर"
                )
                assert member.professional_info[0].company_name_hi == "एक्मे टेक"
                assert member.professional_info[0].designation_hi == "निदेशक"

                await session.rollback()
    finally:
        await engine.dispose()
