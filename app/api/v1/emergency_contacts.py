from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.core.constants import RoleName
from app.core.exceptions import NotFoundException
from app.core.permissions import require_role
from app.core.responses import created, ok, paginated
from app.dependencies import CurrentUser, DBSession, get_current_user
from app.repositories.emergency_contact_repository import EmergencyContactRepository
from app.schemas.emergency_contact import (
    EmergencyContactCreate,
    EmergencyContactOut,
    EmergencyContactUpdate,
)

router = APIRouter(prefix="/emergency-contacts", tags=["Emergency Contacts"])

AUTHENTICATED = Depends(get_current_user)
_check_super_admin = require_role(RoleName.SUPER_ADMIN)


def _require_super_admin(current_user: CurrentUser):
    _check_super_admin(current_user)
    return current_user


SUPER_ADMIN = Depends(_require_super_admin)


@router.get("", dependencies=[AUTHENTICATED])
async def list_emergency_contacts(
    db: DBSession,
    search: str | None = Query(default=None, max_length=200),
    q: str | None = Query(default=None, max_length=200),
    category: str | None = Query(default=None, max_length=50),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
):
    """List and search emergency helpline contacts with phone-prefix and title ranking."""
    effective_search = search if search is not None else q
    repo = EmergencyContactRepository(db)
    items, total = await repo.list_and_search(
        search=effective_search,
        category=category,
        active_only=True,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    total_pages = (total + page_size - 1) // page_size if total > 0 else 0
    return paginated(
        "Emergency contacts fetched successfully",
        [EmergencyContactOut.model_validate(item) for item in items],
        {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        },
    )


@router.post("", dependencies=[SUPER_ADMIN])
async def create_emergency_contact(
    body: EmergencyContactCreate,
    db: DBSession,
):
    repo = EmergencyContactRepository(db)
    contact = await repo.create(**body.model_dump())
    return created(
        "Emergency contact created successfully",
        EmergencyContactOut.model_validate(contact),
    )


@router.patch("/{contact_id}", dependencies=[SUPER_ADMIN])
async def update_emergency_contact(
    contact_id: UUID,
    body: EmergencyContactUpdate,
    db: DBSession,
):
    repo = EmergencyContactRepository(db)
    contact = await repo.get_by_id(contact_id)
    if contact is None:
        raise NotFoundException("EmergencyContact", str(contact_id))
    updated = await repo.update(contact, **body.model_dump(exclude_unset=True))
    return ok(
        "Emergency contact updated successfully",
        EmergencyContactOut.model_validate(updated),
    )


@router.delete("/{contact_id}", dependencies=[SUPER_ADMIN])
async def delete_emergency_contact(
    contact_id: UUID,
    db: DBSession,
):
    repo = EmergencyContactRepository(db)
    contact = await repo.get_by_id(contact_id)
    if contact is None:
        raise NotFoundException("EmergencyContact", str(contact_id))
    await repo.delete(contact)
    return ok("Emergency contact deleted successfully")
