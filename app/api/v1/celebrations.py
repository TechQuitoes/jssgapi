from __future__ import annotations

import hmac
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status

from app.config import get_settings
from app.core.constants import RoleName
from app.core.permissions import Permission, require_role
from app.core.responses import ok, paginated
from app.core.scope import AccessScope
from app.core.security import bearer_scheme
from app.dependencies import (
    CurrentUser,
    DBSession,
    get_current_user,
    require_permission,
)
from app.schemas.celebration import (
    CelebrationAutoWishRunRequest,
    CelebrationSettingsUpdate,
    CelebrationWishLogOut,
)
from app.services.celebration_auto_wish_service import CelebrationAutoWishService
from app.services.celebration_service import CelebrationService
from app.utils.helpers import parse_any_date

router = APIRouter(prefix="/celebrations", tags=["Celebrations"])

READ = Depends(require_permission(Permission.MEMBER_READ))
_check_super_admin = require_role(RoleName.SUPER_ADMIN)


def _require_super_admin(current_user: CurrentUser):
    _check_super_admin(current_user)
    return current_user


SUPER_ADMIN = Depends(_require_super_admin)


async def _require_cron_or_super_admin(
    db: DBSession,
    credentials: Annotated[str | None, Depends(bearer_scheme)] = None,
):
    cron_secret = get_settings().cron_secret.strip()
    if (
        cron_secret
        and credentials
        and hmac.compare_digest(credentials.strip(), cron_secret)
    ):
        return None
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = await get_current_user(db=db, credentials=credentials)
    _check_super_admin(user)
    return user


CRON_OR_ADMIN = Depends(_require_cron_or_super_admin)


@router.get("/birthdays", dependencies=[READ])
async def list_todays_birthdays(
    db: DBSession,
    current_user: CurrentUser,
    on: str | None = Query(
        default=None,
        alias="date",
        description="Day to celebrate (DD/MM/YYYY or YYYY-MM-DD); defaults to today",
    ),
):
    """Today's birthdays, for the member and their spouse.

    Each item carries both people (name, photo, phone_number) and marks whether
    it is the member's or the spouse's birthday, plus their group, location,
    and admin-controlled Hindi/English wish messages.

    All authenticated users (Group Admin, Member, Super Admin) see all
    community birthdays - no group restriction applied.
    """
    target = parse_any_date(on) if on else date.today()
    if target is None:
        target = date.today()

    # Use unrestricted scope so all roles see all community celebrations
    _ = current_user  # keep dependency for auth; scope not used for filtering
    unrestricted_scope = AccessScope(unrestricted=True, group_id=None, member_id=None)
    items = await CelebrationService(db).birthdays(unrestricted_scope, target)
    return ok(
        "Today's birthdays fetched successfully",
        [item.model_dump(mode="json") for item in items],
    )


@router.get("/anniversaries", dependencies=[READ])
async def list_todays_anniversaries(
    db: DBSession,
    current_user: CurrentUser,
    on: str | None = Query(
        default=None,
        alias="date",
        description="Day to celebrate (DD/MM/YYYY or YYYY-MM-DD); defaults to today",
    ),
):
    """Today's wedding anniversaries.

    Each item carries the couple (name, photo, phone_number), how many years
    they have been married, their group and location, and admin-controlled
    Hindi/English wish messages.

    All authenticated users (Group Admin, Member, Super Admin) see all
    community anniversaries - no group restriction applied.
    """
    target = parse_any_date(on) if on else date.today()
    if target is None:
        target = date.today()

    # Use unrestricted scope so all roles see all community celebrations
    _ = current_user  # keep dependency for auth; scope not used for filtering
    unrestricted_scope = AccessScope(unrestricted=True, group_id=None, member_id=None)
    items = await CelebrationService(db).anniversaries(unrestricted_scope, target)
    return ok(
        "Today's anniversaries fetched successfully",
        [item.model_dump(mode="json") for item in items],
    )


@router.get("/settings", dependencies=[SUPER_ADMIN])
async def get_celebration_settings(db: DBSession):
    """Super Admin only: fetch celebration auto-wish settings and wish templates."""
    cfg = await CelebrationService(db).get_settings()
    return ok(
        "Celebration settings fetched successfully",
        cfg.model_dump(mode="json"),
    )


@router.put("/settings", dependencies=[SUPER_ADMIN])
@router.patch("/settings", dependencies=[SUPER_ADMIN])
async def update_celebration_settings(
    body: CelebrationSettingsUpdate,
    current_user: CurrentUser,
    db: DBSession,
):
    """Super Admin only: update auto-wish settings, schedule, and wish templates."""
    cfg = await CelebrationService(db).update_settings(
        body, user_id=current_user.id
    )
    return ok(
        "Celebration settings updated successfully",
        cfg.model_dump(mode="json"),
    )


@router.post("/auto-wish/run", dependencies=[SUPER_ADMIN])
async def run_celebration_auto_wishes(
    current_user: CurrentUser,
    db: DBSession,
    body: CelebrationAutoWishRunRequest | None = Body(default=None),
):
    """Super Admin only: execute the daily celebration auto-wish dispatcher now."""
    target: date | None = None
    dry_run = False
    if body is not None:
        dry_run = body.dry_run
        if body.date:
            target = parse_any_date(body.date)
    summary = await CelebrationAutoWishService(db).run(
        target_date=target,
        dry_run=dry_run,
        respect_schedule=False,
        actor_user_id=current_user.id,
    )
    return ok(
        "Celebration auto-wish run completed",
        summary.to_dict(),
    )


@router.get("/cron", dependencies=[CRON_OR_ADMIN])
@router.post("/cron", dependencies=[CRON_OR_ADMIN])
async def trigger_celebration_cron(
    db: DBSession,
    force: bool = Query(
        default=False,
        description="Run immediately even if current IST time is before auto_wish_time",
    ),
    dry_run: bool = Query(default=False),
    on: str | None = Query(default=None, alias="date"),
):
    """Cron endpoint for serverless/external schedulers (CRON_SECRET or Super Admin)."""
    target = parse_any_date(on) if on else None
    summary = await CelebrationAutoWishService(db).run(
        target_date=target,
        dry_run=dry_run,
        respect_schedule=not force,
    )
    return ok("Celebration cron executed", summary.to_dict())


@router.get("/wish-logs", dependencies=[SUPER_ADMIN])
async def list_celebration_wish_logs(
    db: DBSession,
    wish_date: str | None = Query(
        default=None,
        description="Filter by wish_date (YYYY-MM-DD or DD/MM/YYYY)",
    ),
    occasion: str | None = Query(
        default=None,
        description=(
            "Filter by occasion: member_birthday, spouse_birthday, or anniversary"
        ),
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """Super Admin only: view daily automatic wish delivery logs."""
    parsed_date = parse_any_date(wish_date) if wish_date else None
    rows, total = await CelebrationAutoWishService(db).list_wish_logs(
        wish_date=parsed_date,
        occasion=occasion,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    total_pages = (total + page_size - 1) // page_size if total > 0 else 0
    return paginated(
        "Celebration wish logs fetched successfully",
        [
            CelebrationWishLogOut.model_validate(row).model_dump(mode="json")
            for row in rows
        ],
        {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        },
    )
