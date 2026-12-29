"""Acceptance tests for 100% backend search parity (replacing Flutter client-side search)."""

from __future__ import annotations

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
from app.core.constants import EventType, PaymentStatus, PaymentWorkflow
from app.core.security import hash_password
from app.main import app
from app.models.advertisement import Advertisement
from app.models.event import Event
from app.models.family import FamilyMember
from app.models.fee import Fee
from app.models.group import SocialGroup
from app.models.group_payment_obligation import GroupPaymentObligation
from app.models.jain_tirth import JainTirth
from app.models.location import Location
from app.models.member import Member
from app.models.member_group import MemberGroupMembership
from app.models.payment import Payment, PaymentTransaction
from app.models.receipt import Receipt
from app.models.user import Role, User

PASSWORD = "StrongPass123!"


def _psycopg_url() -> str:
    return get_settings().database_url.replace(
        "postgresql+asyncpg://", "postgresql+psycopg2://"
    )


_SEQ = 0


def _next_phone() -> str:
    global _SEQ
    _SEQ += 1
    base = str(int(time.time() * 100) + _SEQ)[-9:]
    return f"+917{base}"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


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


@pytest.fixture(scope="module")
def parity_world(client):
    engine = create_engine(_psycopg_url(), poolclass=NullPool)
    m = uuid.uuid4().hex[:8]
    num_suffix = str(int(time.time() * 1000))[-5:]
    fam_phone_digits = f"98765{num_suffix}"
    with Session(engine) as session:
        roles = {
            r.name: r
            for r in session.execute(
                select(Role).where(
                    Role.name.in_(["SUPER_ADMIN", "GROUP_ADMIN", "MEMBER", "GUEST"])
                )
            ).scalars()
        }
        pw_hash = hash_password(PASSWORD)

        loc_indore = Location(name="Indore Center", city="Indore", state="Madhya Pradesh", level="CITY")
        loc_bhopal = Location(name="Bhopal Center", city="Bhopal", state="Madhya Pradesh", level="CITY")
        session.add_all([loc_indore, loc_bhopal])
        session.flush()

        grp_a = SocialGroup(
            name=f"ParityGroupAlpha {m}",
            name_hi="पैरिटी ग्रुप अल्फा",
            city="Indore",
            state="Madhya Pradesh",
            category="Youth",
            description="Indore youth wing",
            group_id=f"MP09{m[:4].upper()}",
            location_id=loc_indore.id,
        )
        grp_b = SocialGroup(
            name=f"ParityGroupBeta {m}",
            name_hi="पैरिटी ग्रुप बीटा",
            city="Bhopal",
            state="Madhya Pradesh",
            category="Senior",
            description="Bhopal senior wing",
            group_id=f"MP04{m[:4].upper()}",
            location_id=loc_bhopal.id,
        )
        session.add_all([grp_a, grp_b])
        session.flush()

        u_super = User(
            phone_number=_next_phone(),
            password_hash=pw_hash,
            full_name=f"SuperTrustee {m}",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=roles["SUPER_ADMIN"].id,
            group_id=grp_a.id,
        )
        u_ga = User(
            phone_number=_next_phone(),
            password_hash=pw_hash,
            full_name=f"AdminTrustee {m}",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=roles["GROUP_ADMIN"].id,
            group_id=grp_a.id,
        )
        u_mem_a = User(
            phone_number=_next_phone(),
            password_hash=pw_hash,
            full_name=f"Naman Jain {m}",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=roles["MEMBER"].id,
            group_id=grp_a.id,
        )
        u_mem_b = User(
            phone_number=_next_phone(),
            password_hash=pw_hash,
            full_name=f"Rohan Sharma {m}",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=roles["MEMBER"].id,
            group_id=grp_b.id,
        )
        u_guest = User(
            phone_number=_next_phone(),
            password_hash=pw_hash,
            full_name=f"GuestUser {m}",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=roles["GUEST"].id,
        )
        u_hindi = User(
            phone_number=_next_phone(),
            password_hash=pw_hash,
            full_name=f"Pradeep Agrawal {m}",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=roles["MEMBER"].id,
            group_id=grp_b.id,
        )
        u_pending = User(
            phone_number=_next_phone(),
            password_hash=pw_hash,
            full_name=f"PendingLeaker {m}",
            is_email_verified=True,
            is_phone_verified=True,
            role_id=roles["MEMBER"].id,
            group_id=grp_b.id,
        )
        paged_users = [
            User(
                phone_number=_next_phone(),
                password_hash=pw_hash,
                full_name=f"PageSlice{idx} {m}",
                is_email_verified=True,
                is_phone_verified=True,
                role_id=roles["MEMBER"].id,
                group_id=grp_a.id,
            )
            for idx in range(5)
        ]
        all_users = [u_super, u_ga, u_mem_a, u_mem_b, u_guest, u_hindi, u_pending, *paged_users]
        session.add_all(all_users)
        session.flush()

        m_naman = Member(
            user_id=u_mem_a.id,
            group_id=grp_a.id,
            location_id=loc_indore.id,
            first_name=f"Naman{m}",
            last_name=f"Jain{m}",
            first_name_hi="नमन",
            last_name_hi="जैन",
            membership_number=f"MP-09-001-{m[:4]}",
            contact_phone="+91 98260 55443",
            membership_status="APPROVED",
            profile_data={"city": "Indore", "spouse_name": f"Neha Sethi {m}", "spouse_mobile": "+91 98930 12345"},
        )
        m_rohan = Member(
            user_id=u_mem_b.id,
            group_id=grp_b.id,
            location_id=loc_bhopal.id,
            first_name=f"Rohan{m}",
            last_name=f"Sharma{m}",
            membership_number=f"MP-04-002-{m[:4]}",
            contact_phone="+91 98261 66778",
            membership_status="APPROVED",
            profile_data={"city": "Bhopal"},
        )
        # Hindi-only first_name_hi + English last_name + family spouse
        m_hindi = Member(
            user_id=u_hindi.id,
            group_id=grp_b.id,
            location_id=loc_indore.id,
            first_name="कमल",
            last_name=f"अग्रवाल{m}",
            first_name_hi="कमल",
            last_name_hi="अग्रवाल",
            membership_number=f"MP-09-777-{m[:4]}",
            contact_phone="+91 99112 33445",
            membership_status="APPROVED",
            profile_data={"city": "इंदौर"},
        )
        m_pending = Member(
            user_id=u_pending.id,
            group_id=grp_b.id,
            first_name=f"PendingLeaker{m}",
            last_name="Hidden",
            membership_status="PENDING",
        )
        m_super_trustee = Member(
            user_id=u_super.id,
            group_id=grp_a.id,
            location_id=loc_indore.id,
            first_name=f"ZedSuper{m}",
            last_name="Trustee",
            membership_status="APPROVED",
            is_post_holder=True,
            post_holder_title="National Patron",
        )
        m_admin_trustee = Member(
            user_id=u_ga.id,
            group_id=grp_a.id,
            location_id=loc_indore.id,
            first_name=f"AlphaAdmin{m}",
            last_name="Trustee",
            membership_status="APPROVED",
            is_post_holder=True,
            post_holder_title="Group Admin",
        )
        m_office_trustee = Member(
            group_id=grp_b.id,
            location_id=loc_bhopal.id,
            first_name=f"BetaOffice{m}",
            last_name="Holder",
            membership_status="APPROVED",
            is_post_holder=True,
            post_holder_title="Secretary",
            profile_data={"group_designation": "Secretary", "city": "Bhopal"},
        )
        paged_members = [
            Member(
                user_id=u.id,
                group_id=grp_a.id,
                first_name=f"PageSlice{m}_{idx}",
                last_name="Ordered",
                membership_status="APPROVED",
            )
            for idx, u in enumerate(paged_users)
        ]
        all_members = [
            m_naman, m_rohan, m_hindi, m_pending,
            m_super_trustee, m_admin_trustee, m_office_trustee, *paged_members,
        ]
        session.add_all(all_members)
        session.flush()

        # Secondary group membership for m_naman -> grp_b
        mgm = MemberGroupMembership(member_id=m_naman.id, group_id=grp_b.id, priority=2)
        fam_spouse = FamilyMember(
            member_id=m_rohan.id,
            name=f"Kavita Patni {m}",
            relationship_type="पत्नी (Wife)",
            contact_phone=f"+91 {fam_phone_digits[:5]} {fam_phone_digits[5:]}",
            is_visible=True,
            is_approved=True,
        )
        tirth = JainTirth(
            title=f"Gommatgiri {m}",
            location="Indore Airport Road",
            city="Indore",
            state="Madhya Pradesh",
            description="Digambar Jain Siddha Kshetra",
            status="PUBLISHED",
            is_public=True,
            group_id=grp_b.id,
        )
        ev_all = Event(
            title=f"GlobalAhimsa {m}",
            event_date=date(2027, 2, 10),
            event_time=dt_time(10, 0),
            starts_at=datetime(2027, 2, 10, 10, 0, tzinfo=UTC),
            venue_name="Indore Stadium",
            event_type=EventType.ANNUAL.value,
            status="PUBLISHED",
            is_public=True,
            group_id=None,
        )
        ev_grp_b = Event(
            title=f"BhopalMeet {m}",
            event_date=date(2027, 2, 12),
            event_time=dt_time(11, 0),
            starts_at=datetime(2027, 2, 12, 11, 0, tzinfo=UTC),
            venue_name="Bhopal Hall",
            event_type=EventType.SOCIAL_PROGRAM.value,
            status="PUBLISHED",
            is_public=True,
            group_id=grp_b.id,
        )
        ad_active = Advertisement(
            title=f"JainJewels {m}",
            person_name="Ramesh",
            mobile_number="+919800011122",
            placement="HOME_BANNER",
            status="APPROVED",
            is_active=True,
            currency="INR",
            group_id=grp_a.id,
        )
        fee_ob = GroupPaymentObligation(
            group_id=grp_a.id,
            group_name=grp_a.name,
            billing_period="2026-2027",
            member_count_snapshot=10,
            rate_per_member=50.00,
            expected_amount=500.00,
            collected_amount=500.00,
            pending_amount=0.00,
            status="PAID",
        )
        session.add_all([mgm, fam_spouse, tirth, ev_all, ev_grp_b, ad_active, fee_ob])
        session.flush()

        fee_payment = Payment(
            group_id=grp_a.id,
            obligation_id=fee_ob.id,
            order_id=f"ORD-FEE-{m}",
            workflow=PaymentWorkflow.GROUP_ADMIN_PAYMENT_LINK.value,
            amount=Decimal("500.00"),
            currency="INR",
            status=PaymentStatus.SUCCESS.value,
            provider="RAZORPAY",
            provider_reference=f"pay_rzp_{m}",
            paid_at=datetime(2026, 5, 14, 10, 30, tzinfo=UTC),
            created_by=u_ga.id,
        )
        session.add(fee_payment)
        session.flush()

        fee_tx = PaymentTransaction(
            payment_id=fee_payment.id,
            group_id=grp_a.id,
            obligation_id=fee_ob.id,
            transaction_type="PAYMENT_VERIFY",
            status=PaymentStatus.SUCCESS.value,
            payment_method="upi",
            provider_transaction_id=f"pay_rzp_{m}",
            amount=Decimal("500.00"),
        )
        fee_receipt = Receipt(
            payment_id=fee_payment.id,
            receipt_number=f"JSSG/FEE/26-27/{m[:4]}",
            receipt_type="FEE",
            financial_year="2026-2027",
            payer_name=u_ga.full_name,
            group_id=grp_a.id,
            group_name=grp_a.name,
            order_id=fee_payment.order_id,
            amount=Decimal("500.00"),
            payment_method="upi",
            transaction_id=f"pay_rzp_{m}",
            download_url=f"/api/v1/payments/{fee_payment.id}/receipt/download",
        )
        session.add_all([fee_tx, fee_receipt])
        session.commit()

        data = {
            "engine": engine,
            "m": m,
            "loc_ids": [loc_indore.id, loc_bhopal.id],
            "grp_a_id": grp_a.id,
            "grp_b_id": grp_b.id,
            "grp_a_name": grp_a.name,
            "user_ids": [u.id for u in all_users],
            "member_ids": [x.id for x in all_members],
            "m_naman_id": m_naman.id,
            "m_rohan_id": m_rohan.id,
            "m_hindi_id": m_hindi.id,
            "m_pending_id": m_pending.id,
            "m_super_trustee_id": m_super_trustee.id,
            "m_admin_trustee_id": m_admin_trustee.id,
            "m_office_trustee_id": m_office_trustee.id,
            "paged_ids": [x.id for x in paged_members],
            "tirth_id": tirth.id,
            "ev_all_id": ev_all.id,
            "ev_grp_b_id": ev_grp_b.id,
            "ad_id": ad_active.id,
            "fee_ob_id": fee_ob.id,
            "fee_payment_id": fee_payment.id,
            "fam_phone_digits": fam_phone_digits,
            "num_suffix": num_suffix,
            "tokens": {
                "SUPER_ADMIN": _login(client, u_super.phone_number),
                "GROUP_ADMIN": _login(client, u_ga.phone_number),
                "MEMBER": _login(client, u_mem_a.phone_number),
                "MEMBER_B": _login(client, u_mem_b.phone_number),
                "GUEST": _login(client, u_guest.phone_number),
            },
        }

    yield data

    with Session(engine) as session:
        session.execute(delete(Receipt).where(Receipt.payment_id == data["fee_payment_id"]))
        session.execute(delete(PaymentTransaction).where(PaymentTransaction.payment_id == data["fee_payment_id"]))
        session.execute(delete(Payment).where(Payment.id == data["fee_payment_id"]))
        session.execute(delete(GroupPaymentObligation).where(GroupPaymentObligation.id == data["fee_ob_id"]))
        session.execute(delete(Advertisement).where(Advertisement.id == data["ad_id"]))
        session.execute(delete(Event).where(Event.id.in_([data["ev_all_id"], data["ev_grp_b_id"]])))
        session.execute(delete(JainTirth).where(JainTirth.id == data["tirth_id"]))
        session.execute(delete(FamilyMember).where(FamilyMember.member_id.in_(data["member_ids"])))
        session.execute(delete(MemberGroupMembership).where(MemberGroupMembership.member_id.in_(data["member_ids"])))
        session.execute(delete(Member).where(Member.id.in_(data["member_ids"])))
        session.execute(update(User).where(User.id.in_(data["user_ids"])).values(group_id=None))
        session.execute(delete(User).where(User.id.in_(data["user_ids"])))
        session.execute(delete(SocialGroup).where(SocialGroup.id.in_([data["grp_a_id"], data["grp_b_id"]])))
        session.execute(delete(Location).where(Location.id.in_(data["loc_ids"])))
        session.commit()
    engine.dispose()


def test_case_1_member_and_group_admin_see_full_approved_directory(client, parity_world):
    m = parity_world["m"]
    for role_key in ("MEMBER", "GROUP_ADMIN"):
        headers = _auth(parity_world["tokens"][role_key])
        # Member from another group (Group B) is searchable
        resp = client.get(f"/api/v1/search?q=Rohan{m}&type=members", headers=headers)
        assert resp.status_code == 200, resp.text
        ids = {i["id"] for i in resp.json()["data"]["members"]["items"]}
        assert str(parity_world["m_rohan_id"]) in ids

        # Groups across all groups are searchable
        grp_resp = client.get(f"/api/v1/groups?query=ParityGroupBeta%20{m}", headers=headers)
        assert grp_resp.status_code == 200, grp_resp.text
        assert str(parity_world["grp_b_id"]) in {g["id"] for g in grp_resp.json()["data"]}


def test_case_2_multi_token_and_first_name_prefix_ranking(client, parity_world):
    m = parity_world["m"]
    headers = _auth(parity_world["tokens"]["MEMBER"])
    resp = client.get(f"/api/v1/search?q=n%20jain{m}&type=members", headers=headers)
    assert resp.status_code == 200, resp.text
    items = resp.json()["data"]["members"]["items"]
    assert items[0]["id"] == str(parity_world["m_naman_id"])


def test_case_3_hindi_english_transliteration_both_directions(client, parity_world):
    m = parity_world["m"]
    headers = _auth(parity_world["tokens"]["MEMBER"])

    # Hindi query finds English record (Naman -> नमन, Indore -> इंदौर)
    r_hi_to_en = client.get("/api/v1/search?q=%E0%A4%A8%E0%A4%AE%E0%A4%A8&type=members&page_size=50", headers=headers)
    assert r_hi_to_en.status_code == 200
    assert str(parity_world["m_naman_id"]) in {i["id"] for i in r_hi_to_en.json()["data"]["members"]["items"]}

    r_city = client.get("/api/v1/search?q=%E0%A4%87%E0%A4%82%E0%A4%A6%E0%A5%8C%E0%A4%B0&type=groups&page_size=50", headers=headers)
    assert r_city.status_code == 200
    assert str(parity_world["grp_a_id"]) in {i["id"] for i in r_city.json()["data"]["groups"]["items"]}

    # English query finds Devanagari-only record (कमल अग्रवाल)
    r_en_to_hi = client.get(f"/api/v1/search?q=kamal%20{m}&type=members", headers=headers)
    assert r_en_to_hi.status_code == 200
    assert str(parity_world["m_hindi_id"]) in {i["id"] for i in r_en_to_hi.json()["data"]["members"]["items"]}


def test_case_4_phonetic_fallback_and_clean_short_queries(client, parity_world):
    m = parity_world["m"]
    headers = _auth(parity_world["tokens"]["MEMBER"])

    # Minor spelling variant (3+ chars): "numan" + marker -> matches "Naman" via phonetic key nmn
    r_ph = client.get(f"/api/v1/search?q=numan%20indaur&type=members&page_size=100", headers=headers)
    assert r_ph.status_code == 200
    assert str(parity_world["m_naman_id"]) in {i["id"] for i in r_ph.json()["data"]["members"]["items"]}

    # Short 2-char "nu" should NOT pull "Naman" via phonetic noise
    r_short = client.get(f"/api/v1/search?q=nu&type=members&page_size=100", headers=headers)
    assert r_short.status_code == 200
    assert str(parity_world["m_naman_id"]) not in {i["id"] for i in r_short.json()["data"]["members"]["items"]}


def test_case_5_spouse_name_and_mobile_returns_matched_spouse_name(client, parity_world):
    m = parity_world["m"]
    headers = _auth(parity_world["tokens"]["MEMBER"])

    # Direct profile_data spouse
    r_sp = client.get(f"/api/v1/search?q=Neha%20Sethi%20{m}&type=members", headers=headers)
    assert r_sp.status_code == 200
    item = next(i for i in r_sp.json()["data"]["members"]["items"] if i["id"] == str(parity_world["m_naman_id"]))
    assert item["matched_spouse_name"] == f"Neha Sethi {m}"

    # FamilyMember spouse with Hindi relationship ("पत्नी (Wife)") & mobile
    r_fam = client.get(f"/api/v1/members?query={parity_world['fam_phone_digits']}", headers=headers)
    assert r_fam.status_code == 200
    fam_item = next(i for i in r_fam.json()["data"] if i["id"] == str(parity_world["m_rohan_id"]))
    assert fam_item["matched_spouse_name"] == f"Kavita Patni {m}"


def test_case_6_compact_member_id_and_phone_digits(client, parity_world):
    m = parity_world["m"]
    headers = _auth(parity_world["tokens"]["MEMBER"])

    compact_q = f"mp09001{m[:4]}".lower()
    r_id = client.get(f"/api/v1/search?q={compact_q}&type=members", headers=headers)
    assert r_id.status_code == 200
    assert str(parity_world["m_naman_id"]) in {i["id"] for i in r_id.json()["data"]["members"]["items"]}

    r_ph = client.get("/api/v1/search?q=9826055443&type=members", headers=headers)
    assert r_ph.status_code == 200
    assert str(parity_world["m_naman_id"]) in {i["id"] for i in r_ph.json()["data"]["members"]["items"]}


def test_case_7_guest_restricted_to_advertisements_only(client, parity_world):
    m = parity_world["m"]
    headers = _auth(parity_world["tokens"]["GUEST"])

    r_all = client.get(f"/api/v1/search?q={m}&type=all", headers=headers)
    assert r_all.status_code == 200
    assert list(r_all.json()["data"].keys()) == ["advertisements"]

    for forbidden_type in ("members", "groups", "jain_tirths", "events", "contributions", "fee_payments", "trustees"):
        r_forb = client.get(f"/api/v1/search?q={m}&type={forbidden_type}", headers=headers)
        assert r_forb.status_code == 403, f"{forbidden_type} -> {r_forb.text}"


def test_case_8_pending_members_do_not_leak(client, parity_world):
    m = parity_world["m"]
    for role_key in ("MEMBER", "GROUP_ADMIN", "SUPER_ADMIN"):
        headers = _auth(parity_world["tokens"][role_key])
        resp = client.get(f"/api/v1/search?q=PendingLeaker{m}&type=members", headers=headers)
        assert resp.status_code == 200
        assert resp.json()["data"]["members"]["items"] == []

    # MEMBER requesting status=PENDING is forbidden
    r_mem = client.get(
        f"/api/v1/search?q=PendingLeaker{m}&type=members&status=PENDING",
        headers=_auth(parity_world["tokens"]["MEMBER"]),
    )
    assert r_mem.status_code == 403

    # SUPER_ADMIN explicitly requesting status=PENDING can see it
    r_sa = client.get(
        f"/api/v1/search?q=PendingLeaker{m}&type=members&status=PENDING",
        headers=_auth(parity_world["tokens"]["SUPER_ADMIN"]),
    )
    assert r_sa.status_code == 200
    assert str(parity_world["m_pending_id"]) in {i["id"] for i in r_sa.json()["data"]["members"]["items"]}


def test_case_9_events_visibility_and_timeframe(client, parity_world):
    m = parity_world["m"]
    # MEMBER A belongs to grp_a (primary) and grp_b (secondary), so sees ev_all AND ev_grp_b
    r_a = client.get(
        f"/api/v1/events?search={m}&time_frame=CURRENT",
        headers=_auth(parity_world["tokens"]["MEMBER"]),
    )
    assert r_a.status_code == 200
    ids_a = {i["id"] for i in r_a.json()["data"]}
    assert str(parity_world["ev_all_id"]) in ids_a
    assert str(parity_world["ev_grp_b_id"]) in ids_a


def test_case_10_trustees_search_and_idle_role_sort(client, parity_world):
    m = parity_world["m"]
    headers = _auth(parity_world["tokens"]["MEMBER"])

    # Idle sort: SUPER_ADMIN -> GROUP_ADMIN -> others
    r_idle = client.get("/api/v1/trustees?page_size=100", headers=headers)
    assert r_idle.status_code == 200
    idle_ids = [i["id"] for i in r_idle.json()["data"]]
    assert idle_ids.index(str(parity_world["m_super_trustee_id"])) < idle_ids.index(
        str(parity_world["m_admin_trustee_id"])
    )
    assert idle_ids.index(str(parity_world["m_admin_trustee_id"])) < idle_ids.index(
        str(parity_world["m_office_trustee_id"])
    )

    # Search by designation + group_id filter
    r_search = client.get(
        f"/api/v1/trustees?search=Secretary%20{m}&group_id={parity_world['grp_b_id']}",
        headers=headers,
    )
    assert r_search.status_code == 200
    assert {i["id"] for i in r_search.json()["data"]} == {str(parity_world["m_office_trustee_id"])}


def test_case_11_emergency_contacts_phone_prefix_and_single_char_guard(client, parity_world):
    headers = _auth(parity_world["tokens"]["MEMBER"])

    r_num = client.get("/api/v1/emergency-contacts?search=1", headers=headers)
    assert r_num.status_code == 200, r_num.text
    phones = {i["phone_number"] for i in r_num.json()["data"]}
    assert {"112", "100", "101", "102"}.issubset(phones)

    # Single-char "p" must match "Police Helpline", NOT description containing "help"
    r_p = client.get("/api/v1/emergency-contacts?search=p", headers=headers)
    assert r_p.status_code == 200
    titles = [i["title"] for i in r_p.json()["data"]]
    assert "Police Helpline" in titles
    assert "Cyber Crime Helpline" not in titles


def test_case_12_fee_payment_history_search_all_fields(client, parity_world):
    m = parity_world["m"]
    ga_headers = _auth(parity_world["tokens"]["GROUP_ADMIN"])
    grp_a_id = parity_world["grp_a_id"]
    expected_pid = str(parity_world["fee_payment_id"])

    for q in (
        "2026-2027",
        f"pay_rzp_{m}",
        f"JSSG/FEE/26-27/{m[:4]}",
        f"ParityGroupAlpha",
        f"AdminTrustee {m}",
        "500",
        "upi",
        "14/05/2026",
        "2026-05-14",
    ):
        r1 = client.get(f"/api/v1/groups/{grp_a_id}/payments?search={q}", headers=ga_headers)
        assert r1.status_code == 200, r1.text
        assert expected_pid in {i["payment_id"] for i in r1.json()["data"]}, f"group payments missed {q}"
        assert r1.json()["pagination"]["total"] >= 1

        r2 = client.get(f"/api/v1/payments/annual/my?search={q}", headers=ga_headers)
        assert r2.status_code == 200, r2.text
        assert expected_pid in {i["id"] for i in r2.json()["data"]}, f"annual/my missed {q}"


def test_case_13_pagination_non_overlapping_ordered_slices(client, parity_world):
    m = parity_world["m"]
    headers = _auth(parity_world["tokens"]["MEMBER"])

    seen: list[str] = []
    for page in (1, 2, 3):
        resp = client.get(
            f"/api/v1/members?query=PageSlice{m}&page={page}&page_size=2",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["pagination"]["total"] == 5
        assert body["pagination"]["total_pages"] == 3
        seen.extend(i["id"] for i in body["data"])

    assert len(seen) == 5
    assert len(set(seen)) == 5


def test_case_14_mixed_alphanumeric_does_not_leak_phone_or_phonetic_matches(client, parity_world):
    """Mixed letter+digit tokens must NOT extract digits for phone matching or strip digits for phonetic keys."""
    engine = parity_world["engine"]
    headers = _auth(parity_world["tokens"]["SUPER_ADMIN"])
    sfx = parity_world["num_suffix"]

    with Session(engine) as session:
        # Member & Group with "999" in phone and MP-09-010-* membership numbers
        m76 = Member(
            group_id=parity_world["grp_a_id"],
            first_name="MPTarget76",
            last_name="ExactID",
            membership_number=f"MP090{sfx}76",
            contact_phone=f"+91 98{sfx} 99901"[:20],
            membership_status="APPROVED",
        )
        m13 = Member(
            group_id=parity_world["grp_a_id"],
            first_name="MPOther13",
            last_name="SameGroup",
            membership_number=f"MP090{sfx}13",
            contact_phone=f"+91 98{sfx} 99902"[:20],
            membership_status="APPROVED",
        )
        m31 = Member(
            group_id=parity_world["grp_a_id"],
            first_name="MPOther31",
            last_name="SameGroup",
            membership_number=f"MP090{sfx}31",
            contact_phone=f"+91 98{sfx} 99903"[:20],
            membership_status="APPROVED",
        )
        session.add_all([m76, m13, m31])
        session.commit()
        extra_ids = [m76.id, m13.id, m31.id]

    try:
        # 1. Mixed alphanumeric with 3 digits must return 0 results across all categories
        r_none = client.get("/api/v1/search?q=xyzzynonexistent999", headers=headers)
        assert r_none.status_code == 200, r_none.text
        assert r_none.json()["summary"]["total_results"] == 0, r_none.json()["summary"]

        # 2. Compact ID query "mp090<sfx>76" must return ONLY m76 (not m13 or m31)
        r_id = client.get(f"/api/v1/members?query=mp090{sfx}76", headers=headers)
        assert r_id.status_code == 200, r_id.text
        found_ids = {i["id"] for i in r_id.json()["data"]}
        assert found_ids == {str(m76.id)}

        # 3. Pure-digit query "99901" still triggers phone digit matching
        r_digits = client.get("/api/v1/search?q=99901&type=members", headers=headers)
        assert r_digits.status_code == 200, r_digits.text
        assert str(m76.id) in {i["id"] for i in r_digits.json()["data"]["members"]["items"]}
    finally:
        with Session(engine) as session:
            session.execute(delete(Member).where(Member.id.in_(extra_ids)))
            session.commit()
