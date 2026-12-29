"""add search parity columns, pg_trgm GIN indexes, and emergency_contacts table

Revision ID: u1v2w3x4y5z6
Revises: t1u2v3w4x5y6
Create Date: 2026-12-29 12:10:00.000000
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy import inspect, text
from sqlalchemy.dialects import postgresql

revision = "u1v2w3x4y5z6"
down_revision = "t1u2v3w4x5y6"
branch_labels = None
depends_on = None


_DEFAULT_EMERGENCY_CONTACTS = [
    {
        "title": "National Emergency Number",
        "title_hi": "राष्ट्रीय आपातकालीन नंबर",
        "phone_number": "112",
        "category": "emergency",
        "description": "All-in-one national emergency helpline for police, fire, and medical assistance.",
        "description_hi": "पुलिस, अग्निशमन और चिकित्सा सहायता के लिए राष्ट्रीय आपातकालीन हेल्पलाइन।",
        "is_important": True,
        "sort_order": 1,
    },
    {
        "title": "Police Helpline",
        "title_hi": "पुलिस हेल्पलाइन",
        "phone_number": "100",
        "category": "police",
        "description": "24x7 police emergency and law enforcement assistance.",
        "description_hi": "24x7 पुलिस आपातकालीन सहायता।",
        "is_important": True,
        "sort_order": 2,
    },
    {
        "title": "Fire Brigade",
        "title_hi": "अग्निशमन सेवा",
        "phone_number": "101",
        "category": "fire",
        "description": "Fire emergency and rescue services.",
        "description_hi": "आग और बचाव आपातकालीन सेवा।",
        "is_important": True,
        "sort_order": 3,
    },
    {
        "title": "Ambulance",
        "title_hi": "एम्बुलेंस",
        "phone_number": "102",
        "category": "medical",
        "description": "Medical ambulance and patient transport helpline.",
        "description_hi": "चिकित्सा एम्बुलेंस हेल्पलाइन।",
        "is_important": True,
        "sort_order": 4,
    },
    {
        "title": "Emergency Medical & Disaster Ambulance",
        "title_hi": "आपातकालीन चिकित्सा एम्बुलेंस",
        "phone_number": "108",
        "category": "medical",
        "description": "Free emergency medical, trauma, and accident ambulance service.",
        "description_hi": "निःशुल्क आपातकालीन चिकित्सा एवं दुर्घटना एम्बुलेंस सेवा।",
        "is_important": True,
        "sort_order": 5,
    },
    {
        "title": "Women Helpline",
        "title_hi": "महिला हेल्पलाइन",
        "phone_number": "1091",
        "category": "women",
        "description": "24x7 helpline for women in distress and safety support.",
        "description_hi": "संकट में महिलाओं के लिए 24x7 सुरक्षा हेल्पलाइन।",
        "is_important": False,
        "sort_order": 6,
    },
    {
        "title": "Child Helpline",
        "title_hi": "चाइल्ड हेल्पलाइन",
        "phone_number": "1098",
        "category": "child",
        "description": "Emergency assistance and protection for children.",
        "description_hi": "बच्चों की सहायता और सुरक्षा के लिए हेल्पलाइन।",
        "is_important": False,
        "sort_order": 7,
    },
    {
        "title": "Cyber Crime Helpline",
        "title_hi": "साइबर क्राइम हेल्पलाइन",
        "phone_number": "1930",
        "category": "cyber",
        "description": "Report online financial fraud and cyber crime immediately.",
        "description_hi": "ऑनलाइन वित्तीय धोखाधड़ी और साइबर अपराध की रिपोर्ट करें।",
        "is_important": False,
        "sort_order": 8,
    },
]


def _add_column_if_missing(table_name: str, column: sa.Column, existing_cols: set[str]) -> None:
    if column.name not in existing_cols:
        op.add_column(table_name, column)


def upgrade() -> None:
    conn = None if context.is_offline_mode() else op.get_bind()
    insp = inspect(conn) if conn is not None else None

    if conn is not None:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))

    # 1. members columns
    member_cols = {c["name"] for c in insp.get_columns("members")} if insp else set()
    for col in (
        sa.Column("search_latin", sa.Text(), nullable=True),
        sa.Column("search_phonetic", sa.Text(), nullable=True),
        sa.Column("search_compact_id", sa.String(length=128), nullable=True),
        sa.Column("search_spouse_latin", sa.Text(), nullable=True),
        sa.Column("search_spouse_phonetic", sa.Text(), nullable=True),
        sa.Column("search_spouse_phone", sa.Text(), nullable=True),
        sa.Column("search_phone_digits", sa.String(length=128), nullable=True),
    ):
        _add_column_if_missing("members", col, member_cols)

    # 2. social_groups columns
    group_cols = {c["name"] for c in insp.get_columns("social_groups")} if insp else set()
    for col in (
        sa.Column("category", sa.String(length=100), nullable=True),
        sa.Column("search_latin", sa.Text(), nullable=True),
        sa.Column("search_phonetic", sa.Text(), nullable=True),
    ):
        _add_column_if_missing("social_groups", col, group_cols)

    # 3. jain_tirths columns
    tirth_cols = {c["name"] for c in insp.get_columns("jain_tirths")} if insp else set()
    for col in (
        sa.Column("search_latin", sa.Text(), nullable=True),
        sa.Column("search_phonetic", sa.Text(), nullable=True),
    ):
        _add_column_if_missing("jain_tirths", col, tirth_cols)

    # 4. events columns
    event_cols = {c["name"] for c in insp.get_columns("events")} if insp else set()
    for col in (
        sa.Column("description_hi", sa.Text(), nullable=True),
        sa.Column("venue_name_hi", sa.String(length=255), nullable=True),
        sa.Column("search_latin", sa.Text(), nullable=True),
        sa.Column("search_phonetic", sa.Text(), nullable=True),
    ):
        _add_column_if_missing("events", col, event_cols)

    # 5. locations columns
    loc_cols = {c["name"] for c in insp.get_columns("locations")} if insp else set()
    for col in (
        sa.Column("search_latin", sa.Text(), nullable=True),
        sa.Column("search_phonetic", sa.Text(), nullable=True),
    ):
        _add_column_if_missing("locations", col, loc_cols)

    # 6. emergency_contacts table
    if not insp or not insp.has_table("emergency_contacts"):
        op.create_table(
            "emergency_contacts",
            sa.Column(
                "id",
                postgresql.UUID(as_uuid=True),
                nullable=False,
                server_default=sa.text("gen_random_uuid()"),
            ),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("title_hi", sa.String(length=255), nullable=True),
            sa.Column("phone_number", sa.String(length=50), nullable=False),
            sa.Column("phone_digits", sa.String(length=50), nullable=True),
            sa.Column(
                "category",
                sa.String(length=50),
                nullable=False,
                server_default="general",
            ),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("description_hi", sa.Text(), nullable=True),
            sa.Column(
                "is_important",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
            sa.Column(
                "sort_order", sa.Integer(), nullable=False, server_default="0"
            ),
            sa.Column(
                "is_active",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("true"),
            ),
            sa.Column("search_latin", sa.Text(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_emergency_contacts_title", "emergency_contacts", ["title"])
        op.create_index(
            "ix_emergency_contacts_phone_digits", "emergency_contacts", ["phone_digits"]
        )
        op.create_index(
            "ix_emergency_contacts_category", "emergency_contacts", ["category"]
        )
        op.create_index(
            "ix_emergency_contacts_is_important", "emergency_contacts", ["is_important"]
        )
        op.create_index(
            "ix_emergency_contacts_is_active", "emergency_contacts", ["is_active"]
        )

    # 7. Backfill existing rows & seed default emergency contacts
    if conn is not None:
        from app.utils.search_normalize import (
            build_search_latin_text,
            compact_alnum,
            digits_only,
            text_phonetic_keys,
        )

        # Seed emergency contacts only when empty
        existing_ec = conn.execute(text("SELECT COUNT(*) FROM emergency_contacts")).scalar()
        if not existing_ec:
            for item in _DEFAULT_EMERGENCY_CONTACTS:
                conn.execute(
                    text(
                        """
                        INSERT INTO emergency_contacts (
                            id, title, title_hi, phone_number, phone_digits, category,
                            description, description_hi, is_important, sort_order, is_active, search_latin
                        ) VALUES (
                            :id, :title, :title_hi, :phone_number, :phone_digits, :category,
                            :description, :description_hi, :is_important, :sort_order, true, :search_latin
                        )
                        """
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "title": item["title"],
                        "title_hi": item["title_hi"],
                        "phone_number": item["phone_number"],
                        "phone_digits": digits_only(item["phone_number"]),
                        "category": item["category"],
                        "description": item["description"],
                        "description_hi": item["description_hi"],
                        "is_important": item["is_important"],
                        "sort_order": item["sort_order"],
                        "search_latin": build_search_latin_text(
                            item["title"],
                            item["title_hi"],
                            item["category"],
                            item["description"],
                            item["description_hi"],
                        ),
                    },
                )

        # Backfill locations
        for row in conn.execute(
            text("SELECT id, name, name_hi, city, area, state, pincode FROM locations")
        ).mappings():
            conn.execute(
                text(
                    "UPDATE locations SET search_latin = :latin, search_phonetic = :ph WHERE id = :id"
                ),
                {
                    "id": row["id"],
                    "latin": build_search_latin_text(
                        row["name"], row["name_hi"], row["city"], row["area"], row["state"], row["pincode"]
                    )
                    or None,
                    "ph": text_phonetic_keys(row["name"], row["name_hi"], row["city"], row["area"])
                    or None,
                },
            )

        # Backfill social_groups
        for row in conn.execute(
            text(
                "SELECT id, name, name_hi, group_id, city, state, category, description, description_hi, address, contact_name, contact_name_hi FROM social_groups"
            )
        ).mappings():
            conn.execute(
                text(
                    "UPDATE social_groups SET search_latin = :latin, search_phonetic = :ph WHERE id = :id"
                ),
                {
                    "id": row["id"],
                    "latin": build_search_latin_text(
                        row["name"],
                        row["name_hi"],
                        row["group_id"],
                        row["city"],
                        row["state"],
                        row["category"],
                        row["description"],
                        row["description_hi"],
                        row["address"],
                        row["contact_name"],
                        row["contact_name_hi"],
                    )
                    or None,
                    "ph": text_phonetic_keys(row["name"], row["name_hi"], row["city"]) or None,
                },
            )

        # Backfill jain_tirths
        for row in conn.execute(
            text(
                "SELECT id, title, location, city, state, description, contact_person_name_1, contact_person_name_2 FROM jain_tirths"
            )
        ).mappings():
            conn.execute(
                text(
                    "UPDATE jain_tirths SET search_latin = :latin, search_phonetic = :ph WHERE id = :id"
                ),
                {
                    "id": row["id"],
                    "latin": build_search_latin_text(
                        row["title"],
                        row["location"],
                        row["city"],
                        row["state"],
                        row["description"],
                        row["contact_person_name_1"],
                        row["contact_person_name_2"],
                    )
                    or None,
                    "ph": text_phonetic_keys(
                        row["title"],
                        row["location"],
                        row["city"],
                        row["state"],
                    )
                    or None,
                },
            )

        # Backfill events
        for row in conn.execute(
            text(
                "SELECT id, title, title_hi, description, description_hi, venue_name, venue_name_hi, venue_address, event_type, event_type_other, host_name FROM events"
            )
        ).mappings():
            conn.execute(
                text(
                    "UPDATE events SET search_latin = :latin, search_phonetic = :ph WHERE id = :id"
                ),
                {
                    "id": row["id"],
                    "latin": build_search_latin_text(
                        row["title"],
                        row["title_hi"],
                        row["description"],
                        row["description_hi"],
                        row["venue_name"],
                        row["venue_name_hi"],
                        row["venue_address"],
                        row["event_type"],
                        row["event_type_other"],
                        row["host_name"],
                    )
                    or None,
                    "ph": text_phonetic_keys(
                        row["title"],
                        row["title_hi"],
                        row["venue_name"],
                        row["venue_name_hi"],
                    )
                    or None,
                },
            )

        # Backfill members + family spouses
        spouse_rows: dict = {}
        for frow in conn.execute(
            text(
                "SELECT member_id, name, name_hi, relationship, occupation, occupation_hi, contact_phone FROM family_members"
            )
        ).mappings():
            rel = (frow["relationship"] or "").lower()
            if any(k in rel for k in ("spouse", "wife", "husband", "पत्नी", "पति")):
                spouse_rows.setdefault(frow["member_id"], []).append(frow)

        for mrow in conn.execute(
            text(
                """
                SELECT id, first_name, middle_name, last_name, first_name_hi, middle_name_hi,
                       last_name_hi, contact_email, contact_phone, membership_number,
                       address_line, address_line_hi, occupation_summary, occupation_summary_hi,
                       post_holder_title, profile_data
                FROM members
                """
            )
        ).mappings():
            prof = mrow["profile_data"] if isinstance(mrow["profile_data"], dict) else {}
            latin = (
                build_search_latin_text(
                    mrow["first_name"],
                    mrow["middle_name"],
                    mrow["last_name"],
                    mrow["first_name_hi"],
                    mrow["middle_name_hi"],
                    mrow["last_name_hi"],
                    prof.get("full_name"),
                    mrow["contact_email"],
                    mrow["membership_number"],
                    mrow["address_line"],
                    mrow["address_line_hi"],
                    mrow["occupation_summary"],
                    mrow["occupation_summary_hi"],
                    mrow["post_holder_title"],
                    prof.get("city"),
                    prof.get("state"),
                    prof.get("area"),
                    prof.get("address"),
                    prof.get("pincode"),
                    prof.get("member_occupation"),
                    prof.get("member_education"),
                    prof.get("company_name"),
                    prof.get("group_designation"),
                    prof.get("social_group_name"),
                    prof.get("social_group_association_name"),
                )
                or None
            )
            phonetic = (
                text_phonetic_keys(
                    mrow["first_name"],
                    mrow["middle_name"],
                    mrow["last_name"],
                    mrow["first_name_hi"],
                    mrow["middle_name_hi"],
                    mrow["last_name_hi"],
                    prof.get("full_name"),
                    prof.get("city"),
                    prof.get("social_group_name"),
                    prof.get("social_group_association_name"),
                )
                or None
            )
            compact = " ".join(
                p
                for p in (
                    compact_alnum(mrow["membership_number"]),
                    compact_alnum(str(mrow["id"])),
                )
                if p
            )[:128] or None
            phone_parts = []
            for rp in (mrow["contact_phone"], prof.get("phone"), prof.get("mobile_number")):
                d = digits_only(rp)
                if d:
                    phone_parts.append(d)
                    if d.startswith("91") and len(d) > 10:
                        phone_parts.append(d[2:])
            phone_digits = " ".join(dict.fromkeys(phone_parts))[:128] or None

            fms = spouse_rows.get(mrow["id"], [])
            sp_names = [
                prof.get("spouse_name"),
                prof.get("spouse_occupation"),
                prof.get("spouse_education"),
            ]
            sp_ph_names = [prof.get("spouse_name")]
            sp_phones = []
            if prof.get("spouse_mobile"):
                d = digits_only(prof.get("spouse_mobile"))
                if d:
                    sp_phones.append(d)
                    if d.startswith("91") and len(d) > 10:
                        sp_phones.append(d[2:])
            for fm in fms:
                sp_names.extend([fm["name"], fm["name_hi"], fm["occupation"], fm["occupation_hi"]])
                sp_ph_names.extend([fm["name"], fm["name_hi"]])
                if fm["contact_phone"]:
                    d = digits_only(fm["contact_phone"])
                    if d:
                        sp_phones.append(d)
                        if d.startswith("91") and len(d) > 10:
                            sp_phones.append(d[2:])

            conn.execute(
                text(
                    """
                    UPDATE members
                    SET search_latin = :latin,
                        search_phonetic = :ph,
                        search_compact_id = :cid,
                        search_phone_digits = :pdig,
                        search_spouse_latin = :slatin,
                        search_spouse_phonetic = :sph,
                        search_spouse_phone = :sphone
                    WHERE id = :id
                    """
                ),
                {
                    "id": mrow["id"],
                    "latin": latin,
                    "ph": phonetic,
                    "cid": compact,
                    "pdig": phone_digits,
                    "slatin": build_search_latin_text(*sp_names) or None,
                    "sph": text_phonetic_keys(*sp_ph_names) or None,
                    "sphone": " ".join(dict.fromkeys(sp_phones)) or None,
                },
            )

        # 8. GIN pg_trgm indexes across all searchable tables
        trgm_indexes = [
            ("ix_members_search_latin_trgm", "members", "search_latin"),
            ("ix_members_search_phonetic_trgm", "members", "search_phonetic"),
            ("ix_members_search_compact_id_trgm", "members", "search_compact_id"),
            ("ix_members_search_spouse_latin_trgm", "members", "search_spouse_latin"),
            ("ix_members_search_spouse_phonetic_trgm", "members", "search_spouse_phonetic"),
            ("ix_members_search_spouse_phone_trgm", "members", "search_spouse_phone"),
            ("ix_members_search_phone_digits_trgm", "members", "search_phone_digits"),
            ("ix_members_first_name_trgm", "members", "first_name"),
            ("ix_members_last_name_trgm", "members", "last_name"),
            ("ix_members_membership_number_trgm", "members", "membership_number"),
            ("ix_family_members_name_trgm", "family_members", "name"),
            ("ix_family_members_name_hi_trgm", "family_members", "name_hi"),
            ("ix_social_groups_search_latin_trgm", "social_groups", "search_latin"),
            ("ix_social_groups_search_phonetic_trgm", "social_groups", "search_phonetic"),
            ("ix_social_groups_name_trgm", "social_groups", "name"),
            ("ix_social_groups_city_trgm", "social_groups", "city"),
            ("ix_jain_tirths_search_latin_trgm", "jain_tirths", "search_latin"),
            ("ix_jain_tirths_search_phonetic_trgm", "jain_tirths", "search_phonetic"),
            ("ix_jain_tirths_title_trgm", "jain_tirths", "title"),
            ("ix_events_search_latin_trgm", "events", "search_latin"),
            ("ix_events_search_phonetic_trgm", "events", "search_phonetic"),
            ("ix_events_title_trgm", "events", "title"),
            ("ix_locations_search_latin_trgm", "locations", "search_latin"),
            ("ix_locations_search_phonetic_trgm", "locations", "search_phonetic"),
            ("ix_locations_city_trgm", "locations", "city"),
            ("ix_emergency_contacts_search_latin_trgm", "emergency_contacts", "search_latin"),
            ("ix_emergency_contacts_title_trgm", "emergency_contacts", "title"),
            ("ix_receipts_receipt_number_trgm", "receipts", "receipt_number"),
            ("ix_payments_provider_ref_trgm", "payments", "provider_reference"),
        ]
        for idx_name, table_name, col_name in trgm_indexes:
            conn.execute(
                text(
                    f"CREATE INDEX IF NOT EXISTS {idx_name} ON {table_name} USING gin ({col_name} gin_trgm_ops)"
                )
            )


def downgrade() -> None:
    op.drop_table("emergency_contacts")
    for table, cols in (
        ("locations", ("search_latin", "search_phonetic")),
        ("events", ("description_hi", "venue_name_hi", "search_latin", "search_phonetic")),
        ("jain_tirths", ("search_latin", "search_phonetic")),
        ("social_groups", ("category", "search_latin", "search_phonetic")),
        (
            "members",
            (
                "search_latin",
                "search_phonetic",
                "search_compact_id",
                "search_spouse_latin",
                "search_spouse_phonetic",
                "search_spouse_phone",
                "search_phone_digits",
            ),
        ),
    ):
        for col in cols:
            op.drop_column(table, col)
