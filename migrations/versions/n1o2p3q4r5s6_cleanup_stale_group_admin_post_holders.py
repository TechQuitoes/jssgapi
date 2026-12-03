"""cleanup stale group admin post-holder markers for non-admin members

Revision ID: n1o2p3q4r5s6
Revises: m1n2o3p4q5r6
Create Date: 2026-12-03 17:33:00.000000

Clears stale ``Group Admin`` / ``GROUP_ADMIN`` post-holder titles and
designations left behind on members whose user account is no longer a
``GROUP_ADMIN`` or ``SUPER_ADMIN``.
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "n1o2p3q4r5s6"
down_revision = "m1n2o3p4q5r6"
branch_labels = None
depends_on = None

_ADMIN_TITLES_SQL = (
    "'group admin', 'group_admin', 'groupadmin', 'admin', "
    "'super admin', 'super_admin', 'superadmin'"
)
_POST_HOLDER_DESIGNATIONS_SQL = (
    "'president', 'vice president', 'vice-president', 'chairman', "
    "'chairman & managing director', 'chairman and managing director', "
    "'protector', 'secretary', 'treasurer', 'publicity secretary', "
    "'secretary treasurer', 'secretary/treasurer'"
)


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        text(
            f"""
            -- 1. Remove stale admin-only group_designation from members.profile_data
            UPDATE members m
            SET profile_data = m.profile_data - 'group_designation'
            WHERE m.profile_data IS NOT NULL
              AND m.profile_data ? 'group_designation'
              AND LOWER(REGEXP_REPLACE(BTRIM(COALESCE(m.profile_data->>'group_designation', '')), '\\s+', ' ', 'g'))
                  IN ({_ADMIN_TITLES_SQL})
              AND NOT EXISTS (
                  SELECT 1
                  FROM users u
                  JOIN roles r ON r.id = u.role_id
                  WHERE u.id = m.user_id
                    AND u.is_deleted = false
                    AND UPPER(BTRIM(r.name)) IN ('GROUP_ADMIN', 'SUPER_ADMIN')
              );

            -- 2. Clear stale admin-only designation from professional_information
            UPDATE professional_information pi
            SET designation = CASE
                    WHEN LOWER(REGEXP_REPLACE(BTRIM(COALESCE(pi.designation, '')), '\\s+', ' ', 'g'))
                         IN ({_ADMIN_TITLES_SQL})
                    THEN NULL
                    ELSE pi.designation
                END,
                designation_hi = CASE
                    WHEN LOWER(REGEXP_REPLACE(BTRIM(COALESCE(pi.designation_hi, '')), '\\s+', ' ', 'g'))
                         IN ({_ADMIN_TITLES_SQL})
                    THEN NULL
                    ELSE pi.designation_hi
                END
            FROM members m
            WHERE pi.member_id = m.id
              AND (
                  LOWER(REGEXP_REPLACE(BTRIM(COALESCE(pi.designation, '')), '\\s+', ' ', 'g'))
                  IN ({_ADMIN_TITLES_SQL})
                  OR LOWER(REGEXP_REPLACE(BTRIM(COALESCE(pi.designation_hi, '')), '\\s+', ' ', 'g'))
                  IN ({_ADMIN_TITLES_SQL})
              )
              AND NOT EXISTS (
                  SELECT 1
                  FROM users u
                  JOIN roles r ON r.id = u.role_id
                  WHERE u.id = m.user_id
                    AND u.is_deleted = false
                    AND UPPER(BTRIM(r.name)) IN ('GROUP_ADMIN', 'SUPER_ADMIN')
              );

            -- 3. Clear stale admin-only post_holder_title on members
            UPDATE members m
            SET post_holder_title = NULL
            WHERE m.post_holder_title IS NOT NULL
              AND LOWER(REGEXP_REPLACE(BTRIM(m.post_holder_title), '\\s+', ' ', 'g'))
                  IN ({_ADMIN_TITLES_SQL})
              AND NOT EXISTS (
                  SELECT 1
                  FROM users u
                  JOIN roles r ON r.id = u.role_id
                  WHERE u.id = m.user_id
                    AND u.is_deleted = false
                    AND UPPER(BTRIM(r.name)) IN ('GROUP_ADMIN', 'SUPER_ADMIN')
              );

            -- 4. Turn off is_post_holder where no non-admin title or office designation remains
            UPDATE members m
            SET is_post_holder = false
            WHERE m.is_post_holder = true
              AND BTRIM(COALESCE(m.post_holder_title, '')) = ''
              AND LOWER(REGEXP_REPLACE(BTRIM(COALESCE(m.profile_data->>'group_designation', '')), '\\s+', ' ', 'g'))
                  NOT IN ({_POST_HOLDER_DESIGNATIONS_SQL})
              AND NOT EXISTS (
                  SELECT 1
                  FROM professional_information pi
                  WHERE pi.member_id = m.id
                    AND LOWER(REGEXP_REPLACE(BTRIM(COALESCE(pi.designation, '')), '\\s+', ' ', 'g'))
                        IN ({_POST_HOLDER_DESIGNATIONS_SQL})
              )
              AND NOT EXISTS (
                  SELECT 1
                  FROM users u
                  JOIN roles r ON r.id = u.role_id
                  WHERE u.id = m.user_id
                    AND u.is_deleted = false
                    AND UPPER(BTRIM(r.name)) IN ('GROUP_ADMIN', 'SUPER_ADMIN')
              );

            -- 5. Align stale group_members.role rows
            UPDATE group_members gm
            SET role = 'MEMBER'
            FROM users u
            LEFT JOIN roles r ON r.id = u.role_id
            WHERE gm.user_id = u.id
              AND UPPER(BTRIM(COALESCE(gm.role, ''))) = 'GROUP_ADMIN'
              AND UPPER(BTRIM(COALESCE(r.name, ''))) != 'GROUP_ADMIN';
            """
        )
    )


def downgrade() -> None:
    # Data cleanup migration; stale admin labels should not be restored.
    pass
