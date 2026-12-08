from __future__ import annotations

import logging

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.core.constants import LEGACY_ROLE_ALIASES, RoleName
from app.core.permissions import ROLE_PERMISSIONS, Permission
from app.core.security import hash_password
from app.models.geo import GeoState
from app.models.guest_advertisement_plan import GuestAdvertisementPlan
from app.models.user import Permission as PermissionModel
from app.models.user import Role, RolePermission, User
from app.services.geo_service import import_geo_data
from app.services.schema_guard import ensure_schema, report_missing_tables

logger = logging.getLogger(__name__)


def _collect_permissions() -> dict[str, str]:
    perms: dict[str, str] = {}
    for attr in dir(Permission):
        if attr.startswith("_"):
            continue
        value = getattr(Permission, attr)
        if isinstance(value, str):
            perms[value] = value
    return perms


async def _seed_permissions(session: AsyncSession) -> dict[str, PermissionModel]:
    """Fetch every known permission, inserting only the ones that are missing.

    One SELECT replaces 42 round trips, which matters on a hosted database
    where each query costs real latency on the app's startup path.
    """
    wanted = _collect_permissions()
    rows = await session.execute(
        select(PermissionModel).where(PermissionModel.name.in_(list(wanted)))
    )
    permission_models: dict[str, PermissionModel] = {p.name: p for p in rows.scalars()}
    for name in wanted:
        if name not in permission_models:
            permission_models[name] = await PermissionModel.get_or_create(session, name)
    return permission_models


async def _seed_roles(
    session: AsyncSession, permission_models: dict[str, PermissionModel]
) -> dict[str, Role]:
    role_models: dict[str, Role] = {}
    for role_name in [r.value for r in RoleName]:
        description = _role_descriptions().get(role_name)
        role = await Role.get_or_create(session, RoleName(role_name), description)
        role_models[role_name] = role

    await _retire_legacy_roles(session, role_models)

    # Load the existing grants for every role in one query. Checking each
    # (role, permission) pair separately meant ~250 round trips, which pushed
    # startup past the 60s limit on a hosted Postgres.
    rows = await session.execute(
        select(RolePermission.role_id, RolePermission.permission_id).where(
            RolePermission.role_id.in_([role.id for role in role_models.values()])
        )
    )
    existing = {(role_id, perm_id) for role_id, perm_id in rows.all()}

    for role_name, role in role_models.items():
        for perm_name in ROLE_PERMISSIONS.get(RoleName(role_name), set()):
            perm = permission_models.get(perm_name)
            if perm is None:
                continue
            if (role.id, perm.id) in existing:
                continue
            existing.add((role.id, perm.id))
            session.add(
                RolePermission(
                    role_id=role.id,
                    permission_id=perm.id,
                )
            )
    return role_models


async def _retire_legacy_roles(
    session: AsyncSession, role_models: dict[str, Role]
) -> None:
    """Move accounts off the retired admin tiers and drop those role rows.

    Mirrors migration ``f2b3c4d5e6f7``. Vercel has no migration step, so this is
    what actually collapses the tiers on a deployed environment; running it here
    as well keeps a database that skipped the migration consistent with the
    authorization code.

    Safe to re-run: after the first pass no user references a retired role, so the
    UPDATE matches nothing and the row is already gone.
    """
    result = await session.execute(
        select(Role).where(Role.name.in_(list(LEGACY_ROLE_ALIASES)))
    )
    for role in result.scalars().all():
        survivor = role_models[LEGACY_ROLE_ALIASES[role.name]]
        moved = await session.execute(select(User.id).where(User.role_id == role.id))
        count = len(moved.scalars().all())
        await session.execute(
            update(User).where(User.role_id == role.id).values(role_id=survivor.id)
        )
        await session.delete(role)
        logger.warning(
            "Retired role %s: moved %d account(s) to %s",
            role.name,
            count,
            survivor.name,
        )


async def _create_default_super_admin(
    session: AsyncSession, role_models: dict[str, Role]
) -> None:
    settings = get_settings()
    admin_email = settings.app_env != "production" and "superadmin@jssg.local"
    if not admin_email:
        return
    existing = await session.execute(select(User).where(User.email == admin_email))
    if existing.scalar_one_or_none() is not None:
        return
    user = User(
        email=admin_email,
        phone_number="+910000000000",
        full_name="Super Admin",
        password_hash=hash_password("ChangeMe123!"),
        is_active=True,
        is_email_verified=True,
        role_id=role_models[RoleName.SUPER_ADMIN.value].id,
    )
    session.add(user)
    logger.warning(
        "Created default super admin %s. Change its password immediately.", admin_email
    )


async def _ensure_advertisement_schema_and_settings(session: AsyncSession) -> None:
    """Ensure advertisement config table, plan constraints, and default rows exist."""
    from sqlalchemy import text

    await session.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key VARCHAR(100) PRIMARY KEY,
                value JSONB NOT NULL DEFAULT '{}'::jsonb,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
    )
    await session.execute(
        text(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES (
                'advertisement_settings',
                '{"payment_mode": "TEST_BYPASS", "require_approval": true}'::jsonb,
                now()
            )
            ON CONFLICT (key) DO NOTHING
            """
        )
    )

    # Drop legacy single-column UNIQUE(months) constraint if still present
    has_plans_table = (
        await session.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_name = 'advertisement_subscription_plans')"
            )
        )
    ).scalar()
    if has_plans_table:
        await session.execute(
            text(
                "ALTER TABLE advertisement_subscription_plans "
                "DROP CONSTRAINT IF EXISTS advertisement_subscription_plans_months_key"
            )
        )
        await session.execute(
            text(
                "ALTER TABLE advertisement_subscription_plans "
                "DROP CONSTRAINT IF EXISTS uq_advertisement_subscription_plans_months"
            )
        )
        await session.execute(
            text(
                "ALTER TABLE advertisement_subscription_plans "
                "ALTER COLUMN label TYPE VARCHAR(80)"
            )
        )
        await session.execute(
            text(
                """
                UPDATE advertisement_subscription_plans
                   SET duration_value = months,
                       sort_order = CASE WHEN sort_order = 0 THEN months ELSE sort_order END
                 WHERE duration_value = 1 AND months <> 1
                """
            )
        )


async def _ensure_celebration_schema_and_settings(session: AsyncSession) -> None:
    """Ensure celebration settings seed and celebration_wish_logs table exist."""
    import json

    from sqlalchemy import text

    from app.services.celebration_service import DEFAULT_CELEBRATION_SETTINGS

    await session.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key VARCHAR(100) PRIMARY KEY,
                value JSONB NOT NULL DEFAULT '{}'::jsonb,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
    )
    await session.execute(
        text(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES (:k, CAST(:val AS jsonb), now())
            ON CONFLICT (key) DO NOTHING
            """
        ),
        {
            "k": "celebration_settings",
            "val": json.dumps(DEFAULT_CELEBRATION_SETTINGS, ensure_ascii=False),
        },
    )
    await session.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS celebration_wish_logs (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                member_id UUID NOT NULL REFERENCES members(id) ON DELETE CASCADE,
                occasion VARCHAR(32) NOT NULL,
                wish_date DATE NOT NULL,
                recipient_user_id UUID REFERENCES users(id) ON DELETE SET NULL,
                recipient_phone VARCHAR(30),
                push_sent BOOLEAN NOT NULL DEFAULT false,
                in_app_saved BOOLEAN NOT NULL DEFAULT false,
                whatsapp_sent BOOLEAN NOT NULL DEFAULT false,
                status VARCHAR(32) NOT NULL DEFAULT 'SENT',
                error_details TEXT,
                details JSONB,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                created_by UUID,
                updated_by UUID,
                CONSTRAINT uq_celebration_wish_logs_member_occasion_date
                    UNIQUE (member_id, occasion, wish_date)
            )
            """
        )
    )
    await session.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_celebration_wish_logs_member_id "
            "ON celebration_wish_logs (member_id)"
        )
    )
    await session.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_celebration_wish_logs_wish_date "
            "ON celebration_wish_logs (wish_date)"
        )
    )
    await session.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_celebration_wish_logs_recipient_user_id "
            "ON celebration_wish_logs (recipient_user_id)"
        )
    )


async def _seed_guest_ad_plans(session: AsyncSession) -> None:
    """Seed starter guest advertisement plans once if the table exists and is empty."""
    from sqlalchemy import text

    exists = (
        await session.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_name = 'guest_advertisement_plans')"
            )
        )
    ).scalar()
    if not exists:
        return

    count = await session.execute(select(GuestAdvertisementPlan.id).limit(1))
    if count.first() is not None:
        return

    session.add_all(
        [
            GuestAdvertisementPlan(
                label="1 Month",
                description="1 Month guest advertisement plan",
                duration_type="MONTHS",
                duration_value=1,
                months=1,
                price=1000.00,
                currency="INR",
                sort_order=1,
                is_active=True,
                is_default=True,
            ),
            GuestAdvertisementPlan(
                label="2 Months",
                description="2 Months guest advertisement plan",
                duration_type="MONTHS",
                duration_value=2,
                months=2,
                price=1800.00,
                currency="INR",
                sort_order=2,
                is_active=True,
                is_default=False,
            ),
            GuestAdvertisementPlan(
                label="3 Months",
                description="3 Months guest advertisement plan",
                duration_type="MONTHS",
                duration_value=3,
                months=3,
                price=2500.00,
                currency="INR",
                sort_order=3,
                is_active=True,
                is_default=False,
            ),
        ]
    )


async def _seed_geo_data(session: AsyncSession) -> None:
    """Load the LGD geo master data once, when the tables are still empty.

    Idempotent by construction: the import itself is an upsert keyed by LGD
    code, and this guard skips it entirely on every later boot. A failure here
    must not take the API down (the schema guard already rolled back), so it is
    caught by the caller and only logged.
    """
    count = await session.execute(select(GeoState.id).limit(1))
    if count.first() is not None:
        return
    summary = await import_geo_data(session)
    logger.info(
        "Geo master data seeded: %d states, %d districts, %d cities",
        summary.states_upserted,
        summary.districts_upserted,
        summary.cities_upserted,
    )


_bootstrapped = False


async def bootstrap_app(session_factory: async_sessionmaker[AsyncSession]) -> None:
    global _bootstrapped
    if _bootstrapped:
        return

    async with session_factory() as session:
        try:
            # Reconcile the live schema before anything reads it. Vercel has no
            # migration step, so a deployed column can be missing in the
            # database; this repairs it instead of failing every request.
            await report_missing_tables(session)
            await ensure_schema(session)
        except Exception:
            await session.rollback()
            logger.exception("Schema guard failed")

        try:
            permission_models = await _seed_permissions(session)
            role_models = await _seed_roles(session, permission_models)
            await _create_default_super_admin(session, role_models)
            await _ensure_advertisement_schema_and_settings(session)
            await _ensure_celebration_schema_and_settings(session)
            await _seed_guest_ad_plans(session)
            await session.commit()
            logger.info(
                "Bootstrap complete: roles, permissions and default admin seeded."
            )
        except Exception:
            await session.rollback()
            logger.exception("Bootstrap failed")

        try:
            await _seed_geo_data(session)
            await session.commit()
        except Exception:
            # Master data is a data problem, not an availability problem: the
            # API still boots (group creation just 422s until the import runs).
            await session.rollback()
            logger.exception(
                "Geo master data seeding failed; run scripts/import_geo_data.py"
            )

    _bootstrapped = True


def _role_descriptions() -> dict[str, str]:
    return {
        RoleName.SUPER_ADMIN.value: "Super administrator with full platform access",
        RoleName.GROUP_ADMIN.value: "Administrator for a single social group",
        RoleName.MEMBER.value: "Registered community member",
        RoleName.GUEST.value: "Guest user with limited view access",
    }
