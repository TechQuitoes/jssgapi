from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, date, datetime, time as dt_time
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.core.constants import EventType, GroupObligationStatus, PaymentStatus, PaymentWorkflow
from app.core.security import hash_password
from app.main import app
from app.models.advertisement import Advertisement
from app.models.event import Event
from app.models.family import FamilyMember
from app.models.group import SocialGroup
from app.models.group_payment_obligation import GroupPaymentObligation
from app.models.jain_tirth import JainTirth
from app.models.location import Location
from app.models.member import Member
from app.models.payment import Payment
from app.models.user import Role, User

PASSWORD = "StrongPass123!"


def _psycopg_url() -> str:
    return get_settings().database_url.replace(
        "postgresql+asyncpg://", "postgresql+psycopg2://"
    )


_PHONE_SEQ = 0


def _next_phone() -> str:
    global _PHONE_SEQ
    _PHONE_SEQ += 1
    base = str(int(time.time() * 100) + _PHONE_SEQ)[-9:]
    return f"+916{base}"


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _create_user(engine, role_name: str, phone: str, group_id=None) -> User:
    with Session(engine) as session:
        role = session.execute(
            select(Role).where(Role.name == role_name)
        ).scalar_one()
        user = User(
            phone_number=phone,
            password_hash=hash_password(PASSWORD),
            full_name=f"Search {role_name}",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=role.id,
            group_id=group_id,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        return user


def _create_group(
    engine,
    name: str,
    location_id=None,
    group_code: str | None = None,
    city: str | None = None,
) -> SocialGroup:
    with Session(engine) as session:
        group = SocialGroup(
            name=name,
            location_id=location_id,
            group_id=group_code,
            city=city,
        )
        session.add(group)
        session.commit()
        session.refresh(group)
        return group


def _create_location(engine, name: str, city: str) -> Location:
    with Session(engine) as session:
        location = Location(name=name, city=city, level="CITY")
        session.add(location)
        session.commit()
        session.refresh(location)
        return location


def _create_member(
    engine,
    user_id,
    group_id,
    first_name: str,
    last_name: str = "Member",
    membership_number: str | None = None,
    location_id=None,
    contact_phone: str | None = None,
    profile_data: dict | None = None,
    membership_status: str = "APPROVED",
) -> Member:
    with Session(engine) as session:
        member = Member(
            user_id=user_id,
            group_id=group_id,
            location_id=location_id,
            first_name=first_name,
            last_name=last_name,
            membership_number=membership_number,
            contact_phone=contact_phone,
            profile_data=profile_data or {},
            membership_status=membership_status,
        )
        session.add(member)
        session.commit()
        session.refresh(member)
        return member


def _login(client: TestClient, phone: str) -> str:
    resp = client.post(
        "/api/v1/auth/login",
        json={"phone_number": phone, "password": PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["tokens"]["access_token"]


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module", autouse=True)
def _mock_firebase():
    from unittest import mock

    def _fake_verify_id_token(id_token: str) -> dict:
        return {"uid": f"search-{id_token}", "phone_number": id_token}

    with mock.patch(
        "app.services.auth_service.firebase_verify_id_token", _fake_verify_id_token
    ):
        yield


@pytest.fixture(scope="module")
def world(client):
    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    marker = uuid.uuid4().hex[:8]
    group_code_a = f"MP09{marker[:4].upper()}"
    group_code_b = f"MP04{marker[:4].upper()}"
    member_a_phone = f"+91 98260 {marker[:5]}" if marker[:5].isdigit() else "+91 98260 11223"
    member_a_spouse_phone = "+91 98930 44556"
    member_b_spouse_phone = "+91 98931 77889"

    with Session(engine) as session:
        roles = {
            r.name: r
            for r in session.execute(
                select(Role).where(Role.name.in_(["SUPER_ADMIN", "GROUP_ADMIN", "MEMBER"]))
            ).scalars()
        }
        pw_hash = hash_password(PASSWORD)

        location_a = Location(name=f"SearchCityAlpha{marker}", city=f"NagarIndore{marker}", level="CITY")
        location_b = Location(name=f"SearchCityBeta{marker}", city=f"BhopalCity{marker}", level="CITY")
        session.add_all([location_a, location_b])
        session.flush()

        group_a = SocialGroup(
            name=f"SearchGroupAlpha{marker}",
            location_id=location_a.id,
            group_id=group_code_a,
            city=f"NagarIndore{marker}",
        )
        group_b = SocialGroup(
            name=f"SearchGroupBeta{marker}",
            location_id=location_b.id,
            group_id=group_code_b,
            city=f"BhopalCity{marker}",
        )
        session.add_all([group_a, group_b])
        session.flush()

        super_admin = User(
            phone_number=_next_phone(),
            password_hash=pw_hash,
            full_name="Search SUPER_ADMIN",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=roles["SUPER_ADMIN"].id,
        )
        group_admin = User(
            phone_number=_next_phone(),
            password_hash=pw_hash,
            full_name="Search GROUP_ADMIN",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=roles["GROUP_ADMIN"].id,
            group_id=group_a.id,
        )
        member_a_user = User(
            phone_number=_next_phone(),
            password_hash=pw_hash,
            full_name="Search MEMBER A",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=roles["MEMBER"].id,
        )
        member_b_user = User(
            phone_number=_next_phone(),
            password_hash=pw_hash,
            full_name="Search MEMBER B",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=roles["MEMBER"].id,
        )
        member_n_user = User(
            phone_number=_next_phone(),
            password_hash=pw_hash,
            full_name="Search MEMBER N",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=roles["MEMBER"].id,
        )
        paged_users = [
            User(
                phone_number=_next_phone(),
                password_hash=pw_hash,
                full_name=f"Search Paged {idx}",
                is_email_verified=True,
                is_phone_verified=True,
                role_id=roles["MEMBER"].id,
            )
            for idx in range(3)
        ]
        session.add_all(
            [super_admin, group_admin, member_a_user, member_b_user, member_n_user, *paged_users]
        )
        session.flush()

        member_a = Member(
            user_id=member_a_user.id,
            group_id=group_a.id,
            location_id=location_a.id,
            first_name=f"ZoravarAlpha{marker}",
            last_name=f"Nakhra{marker}",
            membership_number=f"SEARCH-A-{marker}",
            contact_phone=member_a_phone,
            membership_status="APPROVED",
            profile_data={
                "spouse_name": f"NehaSpouse{marker}",
                "spouse_mobile": member_a_spouse_phone,
                "city": f"NagarIndore{marker}",
            },
        )
        member_b = Member(
            user_id=member_b_user.id,
            group_id=group_b.id,
            location_id=location_b.id,
            first_name=f"ZoravarBeta{marker}",
            last_name=f"Kasliwal{marker}",
            membership_number=f"SEARCH-B-{marker}",
            contact_phone="+919827099887",
            membership_status="APPROVED",
            profile_data={"city": f"BhopalCity{marker}"},
        )
        member_n = Member(
            user_id=member_n_user.id,
            group_id=group_a.id,
            location_id=location_a.id,
            first_name=f"Naman{marker}",
            last_name=f"Sethi{marker}",
            membership_number=f"SEARCH-N-{marker}",
            contact_phone="+919900112233",
            membership_status="APPROVED",
        )
        paged_members = [
            Member(
                user_id=user.id,
                group_id=group_a.id,
                first_name=f"Paginate{marker}",
                last_name="Member",
                membership_status="APPROVED",
            )
            for user in paged_users
        ]
        session.add_all([member_a, member_b, member_n, *paged_members])
        session.flush()

        family_spouse = FamilyMember(
            member_id=member_n.id,
            name=f"PoojaFamilySpouse{marker}",
            relationship_type="Spouse",
            contact_phone=member_b_spouse_phone,
            is_visible=True,
            is_approved=True,
        )
        tirth_a = JainTirth(
            title=f"PalitanaTirth{marker}",
            description="Sacred Jain pilgrimage",
            location=f"Shatrunjaya Hill {marker}",
            city=f"Bhavnagar{marker}",
            state="Gujarat",
            contact_person_name_1=f"TirthManager{marker}",
            contact_person_phone_1="+919811122233",
            status="PUBLISHED",
            is_public=True,
            group_id=group_a.id,
        )
        event_a = Event(
            title=f"AhimsaSammelan{marker}",
            description="Community cultural & spiritual program",
            event_date=date(2027, 1, 15),
            event_time=dt_time(18, 30),
            starts_at=datetime(2027, 1, 15, 18, 30, tzinfo=UTC),
            venue_name=f"LabhGangaHall{marker}",
            venue_address="Indore Bypass",
            event_type=EventType.CULTURAL_PROGRAM.value,
            host_name=f"HostRajesh{marker}",
            host_contact_number="+919822233344",
            status="PUBLISHED",
            is_public=True,
            group_id=group_a.id,
            location_id=location_a.id,
        )
        ad_a = Advertisement(
            title=f"MahaveerJewellers{marker}",
            description="Gold and diamond showroom",
            person_name=f"AdOwnerSuresh{marker}",
            mobile_number="+919833344455",
            placement="HOME_BANNER",
            status="APPROVED",
            is_active=True,
            currency="INR",
            group_id=group_a.id,
        )
        contrib_a = Payment(
            member_id=member_a.id,
            group_id=group_a.id,
            order_id=f"ORD-CONTRIB-{marker}",
            workflow=PaymentWorkflow.MEMBER_CONTRIBUTION.value,
            amount=Decimal("2500.00"),
            currency="INR",
            status=PaymentStatus.SUCCESS.value,
            provider="RAZORPAY",
            provider_reference=f"pay_contrib_{marker}",
            provider_metadata=json.dumps(
                {
                    "donor_name": f"DonorAnand{marker}",
                    "donor_phone": "+919844455566",
                    "purpose": f"GoshalaFund{marker}",
                    "donor_user_id": str(member_a_user.id),
                }
            ),
        )
        contrib_b = Payment(
            member_id=member_b.id,
            group_id=group_b.id,
            order_id=f"ORD-CONTRIB-B-{marker}",
            workflow=PaymentWorkflow.MEMBER_CONTRIBUTION.value,
            amount=Decimal("1500.00"),
            currency="INR",
            status=PaymentStatus.SUCCESS.value,
            provider="RAZORPAY",
            provider_reference=f"pay_contrib_b_{marker}",
            provider_metadata=json.dumps(
                {
                    "donor_name": f"DonorBeta{marker}",
                    "donor_phone": "+919855566677",
                    "purpose": f"BetaFund{marker}",
                    "donor_user_id": str(member_b_user.id),
                }
            ),
        )
        ob_a = GroupPaymentObligation(
            group_id=group_a.id,
            group_name=group_a.name,
            billing_period="2026-2027",
            member_count_snapshot=10,
            rate_per_member=100.00,
            expected_amount=1000.00,
            collected_amount=1000.00,
            pending_amount=0.00,
            status=GroupObligationStatus.PAID.value,
            notes=f"AnnualFeeReceipt{marker}",
        )
        ob_b = GroupPaymentObligation(
            group_id=group_b.id,
            group_name=group_b.name,
            billing_period="2026-2027",
            member_count_snapshot=5,
            rate_per_member=100.00,
            expected_amount=500.00,
            collected_amount=0.00,
            pending_amount=500.00,
            status=GroupObligationStatus.UNPAID.value,
        )
        session.add_all(
            [family_spouse, tirth_a, event_a, ad_a, contrib_a, contrib_b, ob_a, ob_b]
        )
        session.commit()
        group_a_id = group_a.id
        group_b_id = group_b.id
        location_a_id = location_a.id
        location_b_id = location_b.id
        member_a_id = member_a.id
        member_b_id = member_b.id
        member_n_id = member_n.id
        member_a_name = member_a.first_name
        member_b_name = member_b.first_name
        member_n_name = member_n.first_name
        member_a_number = member_a.membership_number
        paged_member_ids = [m.id for m in paged_members]
        super_admin_phone = super_admin.phone_number
        group_admin_phone = group_admin.phone_number
        member_a_login_phone = member_a_user.phone_number
        user_ids = [
            super_admin.id,
            group_admin.id,
            member_a_user.id,
            member_b_user.id,
            member_n_user.id,
            *[u.id for u in paged_users],
        ]
        tirth_a_id = tirth_a.id
        event_a_id = event_a.id
        ad_a_id = ad_a.id
        contrib_a_id = contrib_a.id
        contrib_b_id = contrib_b.id
        ob_a_id = ob_a.id
        ob_b_id = ob_b.id

    created = {
        "engine": engine,
        "marker": marker,
        "group_a_id": group_a_id,
        "group_b_id": group_b_id,
        "group_code_a": group_code_a,
        "location_a_id": location_a_id,
        "location_b_id": location_b_id,
        "member_a_id": member_a_id,
        "member_b_id": member_b_id,
        "member_n_id": member_n_id,
        "member_a_name": member_a_name,
        "member_b_name": member_b_name,
        "member_n_name": member_n_name,
        "member_a_number": member_a_number,
        "member_a_phone": member_a_phone,
        "member_a_spouse_phone": member_a_spouse_phone,
        "member_b_spouse_phone": member_b_spouse_phone,
        "tirth_a_id": tirth_a_id,
        "event_a_id": event_a_id,
        "ad_a_id": ad_a_id,
        "contrib_a_id": contrib_a_id,
        "contrib_b_id": contrib_b_id,
        "ob_a_id": ob_a_id,
        "ob_b_id": ob_b_id,
        "paged_member_ids": paged_member_ids,
        "tokens": {
            "SUPER_ADMIN": _login(client, super_admin_phone),
            "GROUP_ADMIN": _login(client, group_admin_phone),
            "MEMBER": _login(client, member_a_login_phone),
        },
        "user_ids": user_ids,
    }

    yield created

    with Session(engine) as session:
        session.execute(
            delete(GroupPaymentObligation).where(
                GroupPaymentObligation.id.in_([ob_a_id, ob_b_id])
            )
        )
        session.execute(
            delete(Payment).where(Payment.id.in_([contrib_a_id, contrib_b_id]))
        )
        session.execute(delete(Advertisement).where(Advertisement.id == ad_a_id))
        session.execute(delete(Event).where(Event.id == event_a_id))
        session.execute(delete(JainTirth).where(JainTirth.id == tirth_a_id))
        member_ids = [member_a_id, member_b_id, member_n_id, *paged_member_ids]
        session.execute(delete(FamilyMember).where(FamilyMember.member_id.in_(member_ids)))
        session.execute(delete(Member).where(Member.id.in_(member_ids)))
        session.execute(
            update(User).where(User.id.in_(created["user_ids"])).values(group_id=None)
        )
        session.execute(delete(User).where(User.id.in_(created["user_ids"])))
        session.execute(
            delete(SocialGroup).where(
                SocialGroup.id.in_([group_a_id, group_b_id])
            )
        )
        session.execute(
            delete(Location).where(Location.id.in_([location_a_id, location_b_id]))
        )
        session.commit()
    engine.dispose()


def test_search_requires_authentication(client, world):
    resp = client.get("/api/v1/search?q=anything")
    assert resp.status_code == 401, resp.text


def test_search_requires_a_query(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    resp = client.get("/api/v1/search", headers=headers)
    assert resp.status_code == 422, resp.text


def test_search_members_by_name(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    resp = client.get(
        f"/api/v1/search?q={world['member_a_name']}&type=members", headers=headers
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    items = body["data"]["members"]["items"]
    ids = {item["id"] for item in items}
    assert str(world["member_a_id"]) in ids
    assert str(world["member_b_id"]) not in ids
    # The member hit carries the full profile shape, not a trimmed one.
    assert "full_name" in items[0]
    assert body["data"]["members"]["pagination"]["total"] >= 1
    assert "groups" not in body["data"]


def test_search_member_by_id(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    resp = client.get(
        f"/api/v1/search?q={world['member_a_id']}&type=members", headers=headers
    )
    assert resp.status_code == 200, resp.text
    ids = {item["id"] for item in resp.json()["data"]["members"]["items"]}
    assert ids == {str(world["member_a_id"])}


def test_search_member_by_membership_number(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    resp = client.get(
        f"/api/v1/search?q={world['member_a_number']}&type=members", headers=headers
    )
    assert resp.status_code == 200, resp.text
    ids = {item["id"] for item in resp.json()["data"]["members"]["items"]}
    assert str(world["member_a_id"]) in ids


def test_search_groups_by_name(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    resp = client.get(
        f"/api/v1/search?q=SearchGroupAlpha{world['marker']}&type=groups",
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    items = resp.json()["data"]["groups"]["items"]
    ids = {item["id"] for item in items}
    assert str(world["group_a_id"]) in ids
    assert str(world["group_b_id"]) not in ids
    assert "members" not in resp.json()["data"]


def test_search_groups_by_member(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    resp = client.get(
        f"/api/v1/search?q={world['member_a_name']}&type=groups", headers=headers
    )
    assert resp.status_code == 200, resp.text
    ids = {item["id"] for item in resp.json()["data"]["groups"]["items"]}
    assert str(world["group_a_id"]) in ids
    assert str(world["group_b_id"]) not in ids


def test_search_groups_by_location(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    resp = client.get(
        f"/api/v1/search?q=SearchCityAlpha{world['marker']}&type=groups",
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    items = resp.json()["data"]["groups"]["items"]
    ids = {item["id"] for item in items}
    assert str(world["group_a_id"]) in ids
    assert str(world["group_b_id"]) not in ids


def test_search_groups_report_location_and_member_count(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    resp = client.get(
        f"/api/v1/search?q=SearchGroupAlpha{world['marker']}&type=groups",
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    item = next(
        i
        for i in resp.json()["data"]["groups"]["items"]
        if i["id"] == str(world["group_a_id"])
    )
    assert item["location_name"] == f"SearchCityAlpha{world['marker']}"
    assert item["member_count"] >= 1


def test_search_type_all_returns_both_sections(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    resp = client.get(
        f"/api/v1/search?q={world['member_a_name']}", headers=headers
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert "members" in data and "groups" in data
    assert resp.json()["query"]["type"] == "all"


def test_search_members_is_paginated(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    resp = client.get(
        f"/api/v1/search?q=Paginate{world['marker']}&type=members"
        "&page=1&page_size=2",
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    section = resp.json()["data"]["members"]
    assert len(section["items"]) == 2
    assert section["pagination"]["total"] >= 3
    assert section["pagination"]["total_pages"] >= 2


def test_group_admin_search_is_scoped(client, world):
    """GROUP_ADMIN searches full approved member & group directories unless group_id is passed."""
    headers = _auth(world["tokens"]["GROUP_ADMIN"])

    # Full directory access across groups for members & groups
    resp = client.get(
        f"/api/v1/search?q={world['member_b_name']}&type=members", headers=headers
    )
    assert resp.status_code == 200, resp.text
    assert str(world["member_b_id"]) in {
        item["id"] for item in resp.json()["data"]["members"]["items"]
    }

    # Explicit group_id narrows results
    resp_narrow = client.get(
        f"/api/v1/search?q={world['member_b_name']}&type=members&group_id={world['group_a_id']}",
        headers=headers,
    )
    assert resp_narrow.status_code == 200, resp_narrow.text
    assert resp_narrow.json()["data"]["members"]["items"] == []

    resp_groups = client.get("/api/v1/search?q=SearchGroup&type=groups", headers=headers)
    assert resp_groups.status_code == 200, resp_groups.text
    ids = {item["id"] for item in resp_groups.json()["data"]["groups"]["items"]}
    assert str(world["group_a_id"]) in ids
    assert str(world["group_b_id"]) in ids


def test_single_character_search_matches_name_surname_city_and_spouse(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    resp = client.get("/api/v1/search?q=n&type=members&page_size=100", headers=headers)
    assert resp.status_code == 200, resp.text
    items = resp.json()["data"]["members"]["items"]
    ids = [item["id"] for item in items]
    # Naman (starts with N), member_a (surname Nakhra + city NagarIndore + spouse Neha)
    assert str(world["member_n_id"]) in ids
    assert str(world["member_a_id"]) in ids
    # Prefix match on first_name ('Naman...') must rank ahead of surname/city match ('ZoravarAlpha...')
    assert ids.index(str(world["member_n_id"])) < ids.index(str(world["member_a_id"]))


def test_search_member_by_surname_city_phone_and_spouse(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    m = world["marker"]

    # Surname
    r_surname = client.get(f"/api/v1/search?q=Nakhra{m}&type=members", headers=headers)
    assert r_surname.status_code == 200
    assert str(world["member_a_id"]) in {i["id"] for i in r_surname.json()["data"]["members"]["items"]}

    # City
    r_city = client.get(f"/api/v1/search?q=NagarIndore{m}&type=members", headers=headers)
    assert r_city.status_code == 200
    assert str(world["member_a_id"]) in {i["id"] for i in r_city.json()["data"]["members"]["items"]}

    # Member phone (stored with spaces "+91 98260 11223", searched without spaces)
    digits = world["member_a_phone"].replace("+91", "").replace(" ", "")
    r_phone = client.get(f"/api/v1/search?q={digits}&type=members", headers=headers)
    assert r_phone.status_code == 200
    assert str(world["member_a_id"]) in {i["id"] for i in r_phone.json()["data"]["members"]["items"]}

    # Spouse name in profile_data
    r_spouse_name = client.get(f"/api/v1/search?q=NehaSpouse{m}&type=members", headers=headers)
    assert r_spouse_name.status_code == 200
    assert str(world["member_a_id"]) in {i["id"] for i in r_spouse_name.json()["data"]["members"]["items"]}

    # Spouse mobile in profile_data (normalized digits without spaces/+91)
    r_spouse_phone = client.get("/api/v1/search?q=9893044556&type=members", headers=headers)
    assert r_spouse_phone.status_code == 200
    assert str(world["member_a_id"]) in {i["id"] for i in r_spouse_phone.json()["data"]["members"]["items"]}

    # Spouse name & phone in FamilyMember table
    r_fam_name = client.get(f"/api/v1/search?q=PoojaFamilySpouse{m}&type=members", headers=headers)
    assert r_fam_name.status_code == 200
    assert str(world["member_n_id"]) in {i["id"] for i in r_fam_name.json()["data"]["members"]["items"]}

    r_fam_phone = client.get("/api/v1/search?q=9893177889&type=members", headers=headers)
    assert r_fam_phone.status_code == 200
    assert str(world["member_n_id"]) in {i["id"] for i in r_fam_phone.json()["data"]["members"]["items"]}

    # Multi-word query combining first name and city
    r_multi = client.get(f"/api/v1/search?q=Naman{m}%20NagarIndore{m}&type=members", headers=headers)
    assert r_multi.status_code == 200
    assert str(world["member_n_id"]) in {i["id"] for i in r_multi.json()["data"]["members"]["items"]}


def test_search_group_by_business_code(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    resp = client.get(f"/api/v1/search?q={world['group_code_a']}&type=groups", headers=headers)
    assert resp.status_code == 200, resp.text
    ids = {item["id"] for item in resp.json()["data"]["groups"]["items"]}
    assert str(world["group_a_id"]) in ids


def test_search_all_categories_and_aliases(client, world):
    headers = _auth(world["tokens"]["SUPER_ADMIN"])
    m = world["marker"]

    # 1. type=all returns all 7 sections + summary
    r_all = client.get(f"/api/v1/search?q={m}&type=all", headers=headers)
    assert r_all.status_code == 200, r_all.text
    body = r_all.json()
    for section in (
        "members",
        "groups",
        "jain_tirths",
        "events",
        "advertisements",
        "contributions",
        "fee_payments",
    ):
        assert section in body["data"], f"Missing section {section}"
        assert body["data"][section]["pagination"]["total"] >= 1
    assert body["summary"]["total_results"] >= 7

    # 2. Jain Tirth + alias "thirth" (including city & contact search)
    r_tirth = client.get(f"/api/v1/search?q=Bhavnagar{m}&type=thirth", headers=headers)
    assert r_tirth.status_code == 200, r_tirth.text
    assert r_tirth.json()["query"]["type"] == "jain_tirths"
    assert str(world["tirth_a_id"]) in {
        i["id"] for i in r_tirth.json()["data"]["jain_tirths"]["items"]
    }

    # 3. Events + alias "activities" (by title, venue, host)
    r_events = client.get(f"/api/v1/search?q=HostRajesh{m}&type=activities", headers=headers)
    assert r_events.status_code == 200, r_events.text
    assert r_events.json()["query"]["type"] == "events"
    assert str(world["event_a_id"]) in {
        i["id"] for i in r_events.json()["data"]["events"]["items"]
    }

    # 4. Advertisements + alias "ad" + standalone endpoint
    r_ads = client.get(f"/api/v1/search?q=AdOwnerSuresh{m}&type=ad", headers=headers)
    assert r_ads.status_code == 200, r_ads.text
    assert r_ads.json()["query"]["type"] == "advertisements"
    assert str(world["ad_a_id"]) in {
        i["id"] for i in r_ads.json()["data"]["advertisements"]["items"]
    }
    r_ads_list = client.get(f"/api/v1/advertisements?search=MahaveerJewellers{m}", headers=headers)
    assert r_ads_list.status_code == 200, r_ads_list.text
    assert str(world["ad_a_id"]) in {i["id"] for i in r_ads_list.json()["data"]}

    # 5. Contributions + standalone endpoint
    r_contrib = client.get(f"/api/v1/search?q=GoshalaFund{m}&type=contributions", headers=headers)
    assert r_contrib.status_code == 200, r_contrib.text
    assert str(world["contrib_a_id"]) in {
        i["id"] for i in r_contrib.json()["data"]["contributions"]["items"]
    }
    r_contrib_list = client.get(
        f"/api/v1/payments/contributions?search=DonorAnand{m}", headers=headers
    )
    assert r_contrib_list.status_code == 200, r_contrib_list.text
    assert str(world["contrib_a_id"]) in {i["id"] for i in r_contrib_list.json()["data"]}

    # 6. Fee payments + alias "fees" (by group code, notes, group name)
    r_fees = client.get(f"/api/v1/search?q={world['group_code_a']}&type=fees", headers=headers)
    assert r_fees.status_code == 200, r_fees.text
    assert r_fees.json()["query"]["type"] == "fee_payments"
    assert str(world["ob_a_id"]) in {
        i["id"] for i in r_fees.json()["data"]["fee_payments"]["items"]
    }


def test_member_and_group_admin_category_permissions_and_scoping(client, world):
    m = world["marker"]

    # MEMBER calling type=all succeeds with permitted sections (no fee_payments)
    member_headers = _auth(world["tokens"]["MEMBER"])
    r_member_all = client.get(f"/api/v1/search?q={m}&type=all", headers=member_headers)
    assert r_member_all.status_code == 200, r_member_all.text
    m_data = r_member_all.json()["data"]
    assert "members" in m_data
    assert "jain_tirths" in m_data
    assert "events" in m_data
    assert "advertisements" in m_data
    assert "contributions" in m_data
    assert "fee_payments" not in m_data

    # MEMBER sees only their own contribution, not member_b's
    contrib_ids = {i["id"] for i in m_data["contributions"]["items"]}
    assert str(world["contrib_a_id"]) in contrib_ids
    assert str(world["contrib_b_id"]) not in contrib_ids

    # MEMBER explicitly requesting fee_payments gets 403
    r_member_fee = client.get(
        f"/api/v1/search?q={m}&type=fee_payments", headers=member_headers
    )
    assert r_member_fee.status_code == 403, r_member_fee.text

    # GROUP_ADMIN fee_payments & contributions are scoped to their own group
    ga_headers = _auth(world["tokens"]["GROUP_ADMIN"])
    r_ga_fees = client.get(f"/api/v1/search?q=2026-2027&type=fee_payments", headers=ga_headers)
    assert r_ga_fees.status_code == 200, r_ga_fees.text
    fee_ids = {i["id"] for i in r_ga_fees.json()["data"]["fee_payments"]["items"]}
    assert str(world["ob_a_id"]) in fee_ids
    assert str(world["ob_b_id"]) not in fee_ids

    r_ga_contrib = client.get(f"/api/v1/search?q={m}&type=contributions", headers=ga_headers)
    assert r_ga_contrib.status_code == 200, r_ga_contrib.text
    ga_contrib_ids = {i["id"] for i in r_ga_contrib.json()["data"]["contributions"]["items"]}
    assert str(world["contrib_a_id"]) in ga_contrib_ids
    assert str(world["contrib_b_id"]) not in ga_contrib_ids
