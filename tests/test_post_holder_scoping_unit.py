from __future__ import annotations

import re
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.api.v1.groups import _serialize_groups_with_counts
from app.core.constants import RoleName
from app.models.member import Member
from app.models.member_group import MemberGroupMembership
from app.repositories.group_repository import GroupRepository
from app.repositories.member_repository import post_holder_filter


def _compile_pg(stmt) -> str:
    return str(
        stmt.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


def test_post_holder_filter_unscoped_preserves_global_query():
    sql = _compile_pg(select(Member.id).where(post_holder_filter()))
    assert "members.is_post_holder IS true" in sql
    assert "users.group_id" not in sql
    assert "member_group_memberships" not in sql


def test_post_holder_filter_group_scoped_restricts_secondary_memberships():
    target_group = uuid.uuid4()
    sql = _compile_pg(
        select(Member.id).where(post_holder_filter(group_id=target_group))
    )

    # GROUP_ADMIN must be scoped to users.group_id == target_group
    # (or legacy null -> primary group)
    assert f"users.group_id = '{target_group}'" in sql
    assert "users.group_id IS NULL" in sql
    # Non-admin post holders, SUPER_ADMIN, and designations must be scoped
    # to the member's primary group
    assert f"members.group_id = '{target_group}'" in sql
    assert "priority = 1" in sql
    assert not re.search(
        r"FROM member_group_memberships AS member_group_memberships_\d+, members\b",
        sql,
    )


def test_post_holder_filter_group_scoped_with_explicit_role():
    target_group = uuid.uuid4()
    admin_sql = _compile_pg(
        select(Member.id).where(
            post_holder_filter(RoleName.GROUP_ADMIN, group_id=target_group)
        )
    )
    assert f"users.group_id = '{target_group}'" in admin_sql
    assert "SUPER_ADMIN" not in admin_sql
    assert ", members" not in admin_sql

    super_sql = _compile_pg(
        select(Member.id).where(
            post_holder_filter(RoleName.SUPER_ADMIN, group_id=target_group)
        )
    )
    assert f"members.group_id = '{target_group}'" in super_sql
    assert "priority = 1" in super_sql
    assert "GROUP_ADMIN" not in super_sql
    assert ", members" not in super_sql


@pytest.mark.asyncio
async def test_get_post_holder_counts_scopes_both_legacy_and_membership_branches():
    group_a = uuid.uuid4()
    group_b = uuid.uuid4()

    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.all.return_value = [(group_a, 1), (group_b, 1)]
    session.execute.return_value = mock_result

    repo = GroupRepository(session)
    counts = await repo.get_post_holder_counts([group_a, group_b])

    assert counts == {group_a: 1, group_b: 1}
    assert session.execute.call_count == 1
    executed_stmt = session.execute.call_args.args[0]
    sql = _compile_pg(executed_stmt)

    # Legacy branch scopes post_holder_filter to members.group_id
    assert "users.group_id = members.group_id" in sql
    # Membership branch scopes post_holder_filter to member_group_memberships.group_id
    assert "users.group_id = member_group_memberships.group_id" in sql
    assert "members.group_id = member_group_memberships.group_id" in sql
    assert re.search(
        r"member_group_memberships_\d+\.group_id = member_group_memberships\.group_id",
        sql,
    )
    assert re.search(r"member_group_memberships_\d+\.priority = 1", sql)
    assert not re.search(
        r"FROM member_group_memberships AS member_group_memberships_\d+, members\b",
        sql,
    )


@pytest.mark.asyncio
async def test_serialize_groups_with_counts_populates_member_and_post_holder_counts():
    group_a = uuid.uuid4()
    group_b = uuid.uuid4()

    def _fake_group(gid: uuid.UUID, name: str):
        return SimpleNamespace(
            id=gid,
            group_id=None,
            name=name,
            name_hi=None,
            description=None,
            description_hi=None,
            city="Ratlam",
            state="Madhya Pradesh",
            contact_name=None,
            contact_email=None,
            contact_phone=None,
            address=None,
            logo_url=None,
            payment_qr_url=None,
            status="ACTIVE",
            is_active=True,
            location_id=None,
            admins=[],
            member_count=0,
            post_holder_count=0,
            created_at="2026-01-01T00:00:00",
            updated_at="2026-01-01T00:00:00",
        )

    mock_repo = MagicMock()
    mock_repo.get_member_counts = AsyncMock(return_value={group_a: 1, group_b: 2})
    mock_repo.get_post_holder_counts = AsyncMock(return_value={group_a: 1, group_b: 1})

    serialized = await _serialize_groups_with_counts(
        mock_repo,
        [_fake_group(group_a, "Group A"), _fake_group(group_b, "Group B")],
    )

    by_id = {item["id"]: item for item in serialized}
    assert by_id[str(group_a)]["member_count"] == 1
    assert by_id[str(group_a)]["post_holder_count"] == 1
    assert by_id[str(group_b)]["member_count"] == 2
    assert by_id[str(group_b)]["post_holder_count"] == 1


def test_get_post_holder_counts_column_reference_in_membership_links():
    """Ensure MemberGroupMembership.group_id is correlated inside EXISTS subqueries."""
    stmt = (
        select(MemberGroupMembership.group_id, MemberGroupMembership.member_id)
        .select_from(MemberGroupMembership)
        .join(Member, Member.id == MemberGroupMembership.member_id)
        .where(post_holder_filter(group_id=MemberGroupMembership.group_id))
    )
    sql = _compile_pg(stmt)
    assert "users.group_id = member_group_memberships.group_id" in sql
    assert "members.group_id = member_group_memberships.group_id" in sql
    assert re.search(
        r"member_group_memberships_\d+\.group_id = member_group_memberships\.group_id",
        sql,
    )
    assert not re.search(
        r"FROM member_group_memberships AS member_group_memberships_\d+, members\b",
        sql,
    )
