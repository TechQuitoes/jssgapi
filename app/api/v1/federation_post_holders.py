from __future__ import annotations

import json
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from app.core.constants import AuditAction
from app.core.exceptions import BadRequestException, NotFoundException
from app.core.permissions import Permission
from app.core.responses import created, ok, paginated
from app.dependencies import CurrentUser, DBSession, require_permission
from app.models.federation_post_holder import (
    FederationPostHolder,
    FederationPostHolderMember,
)
from app.repositories.federation_post_holder_repository import (
    FederationPostHolderMemberRepository,
    FederationPostHolderRepository,
)
from app.schemas.federation_post_holder import (
    FederationPostHolderCreate,
    FederationPostHolderMemberCreate,
    FederationPostHolderMemberFormItem,
    FederationPostHolderMemberOut,
    FederationPostHolderMemberUpdate,
    FederationPostHolderOut,
    FederationPostHolderUpdate,
)
from app.services.audit_service import AuditService
from app.services.federation_post_holder_service import FederationPostHolderService

router = APIRouter(
    prefix="/federation-post-holders",
    tags=["Federation Post Holders"],
)

READ = Depends(require_permission(Permission.FEDERATION_POST_HOLDER_READ))
CREATE = Depends(require_permission(Permission.FEDERATION_POST_HOLDER_CREATE))
UPDATE = Depends(require_permission(Permission.FEDERATION_POST_HOLDER_UPDATE))
DELETE = Depends(require_permission(Permission.FEDERATION_POST_HOLDER_DELETE))

_FORM_MEMBERS_ADAPTER = TypeAdapter(list[FederationPostHolderMemberFormItem])


async def _get_post_holder_or_404(
    db: DBSession, post_holder_id: UUID
) -> FederationPostHolder:
    item = await FederationPostHolderRepository(db).get_by_id(post_holder_id)
    if item is None:
        raise NotFoundException("Federation post holder", str(post_holder_id))
    return item


async def _get_member_or_404(
    db: DBSession, post_holder_id: UUID, member_id: UUID
) -> FederationPostHolderMember:
    member = await FederationPostHolderMemberRepository(db).get_member(
        post_holder_id, member_id
    )
    if member is None:
        raise NotFoundException("Federation post holder member", str(member_id))
    return member


def _parse_members_json(raw: str) -> list[FederationPostHolderMemberFormItem]:
    try:
        decoded = json.loads(raw or "[]")
    except json.JSONDecodeError as exc:
        raise BadRequestException(
            "members_json must be valid JSON", "INVALID_MEMBERS_JSON"
        ) from exc
    if not isinstance(decoded, list):
        raise BadRequestException(
            "members_json must be a JSON array", "INVALID_MEMBERS_JSON"
        )
    try:
        return _FORM_MEMBERS_ADAPTER.validate_python(decoded)
    except PydanticValidationError as exc:
        raise BadRequestException(
            f"Invalid members_json entry: {exc.errors()[0].get('msg', 'Invalid data')}",
            "INVALID_MEMBERS_JSON",
        ) from exc


@router.get("", dependencies=[READ])
async def list_federation_post_holders(
    db: DBSession,
    current_user: CurrentUser,
    search: str | None = Query(default=None, max_length=255),
    is_active: bool | None = Query(default=None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """List federation post holders along with their members for display."""
    _ = current_user
    repo = FederationPostHolderRepository(db)
    total = await repo.count_filtered(search=search, is_active=is_active)
    items = await repo.list_filtered(
        search=search,
        is_active=is_active,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    return paginated(
        "Federation post holders fetched successfully",
        [FederationPostHolderOut.model_validate(item) for item in items],
        {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size if total > 0 else 0,
        },
    )


@router.get("/{post_holder_id}", dependencies=[READ])
async def get_federation_post_holder(
    post_holder_id: UUID,
    db: DBSession,
    current_user: CurrentUser,
):
    """Fetch a single federation post holder and all its members."""
    _ = current_user
    item = await _get_post_holder_or_404(db, post_holder_id)
    return ok(
        "Federation post holder fetched successfully",
        FederationPostHolderOut.model_validate(item),
    )


@router.post("", dependencies=[CREATE])
async def create_federation_post_holder(
    body: FederationPostHolderCreate,
    current_user: CurrentUser,
    db: DBSession,
):
    """Create a federation post holder with zero or more members (JSON)."""
    service = FederationPostHolderService(db)
    item = await service.create_post_holder(body, user_id=current_user.id)
    await AuditService(db).log(
        AuditAction.FEDERATION_POST_HOLDER_CREATE,
        user_id=current_user.id,
        entity_type="federation_post_holder",
        entity_id=item.id,
        details={"name": item.name, "member_count": len(item.members)},
    )
    await db.flush()
    refreshed = await _get_post_holder_or_404(db, item.id)
    return created(
        "Federation post holder created successfully",
        FederationPostHolderOut.model_validate(refreshed),
    )


@router.post("/form", dependencies=[CREATE])
async def create_federation_post_holder_form(
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
    name: str = Form(...),
    sort_order: int = Form(default=0),
    is_active: bool = Form(default=True),
    members_json: str = Form(default="[]"),
    photos: list[UploadFile] = File(default=[]),
):
    """Create a federation post holder with multiple members and profile photos."""
    parsed_members = _parse_members_json(members_json)
    explicit_indices = any(m.photo_index is not None for m in parsed_members)
    if explicit_indices:
        for idx, member_item in enumerate(parsed_members):
            if member_item.photo_index is not None and member_item.photo_index >= len(
                photos
            ):
                raise BadRequestException(
                    f"members_json[{idx}].photo_index={member_item.photo_index} "
                    f"is out of range for {len(photos)} uploaded photo(s)",
                    "INVALID_PHOTO_INDEX",
                )

    try:
        create_payload = FederationPostHolderCreate(
            name=name,
            sort_order=sort_order,
            is_active=is_active,
            members=[
                FederationPostHolderMemberCreate(
                    member_name=m.member_name,
                    designation=m.designation,
                    profile_photo_url=m.profile_photo_url,
                    sort_order=m.sort_order,
                )
                for m in parsed_members
            ],
        )
    except PydanticValidationError as exc:
        raise BadRequestException(
            exc.errors()[0].get("msg", "Invalid federation post holder payload"),
            "VALIDATION_ERROR",
        ) from exc

    photo_uploads: dict[int, tuple[str | None, bytes, str | None]] = {}
    for idx, member_item in enumerate(parsed_members):
        photo_idx = member_item.photo_index if explicit_indices else idx
        if photo_idx is None or photo_idx >= len(photos):
            continue
        upload = photos[photo_idx]
        content = await upload.read()
        if content:
            photo_uploads[idx] = (upload.filename, content, upload.content_type)

    service = FederationPostHolderService(db)
    item = await service.create_post_holder(
        create_payload,
        user_id=current_user.id,
        photo_uploads=photo_uploads or None,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        base_url=str(request.base_url),
    )

    await AuditService(db).log(
        AuditAction.FEDERATION_POST_HOLDER_CREATE,
        user_id=current_user.id,
        entity_type="federation_post_holder",
        entity_id=item.id,
        details={"name": item.name, "member_count": len(item.members)},
    )
    await db.flush()
    refreshed = await _get_post_holder_or_404(db, item.id)
    return created(
        "Federation post holder created successfully",
        FederationPostHolderOut.model_validate(refreshed),
    )


@router.patch("/{post_holder_id}", dependencies=[UPDATE])
async def update_federation_post_holder(
    post_holder_id: UUID,
    body: FederationPostHolderUpdate,
    current_user: CurrentUser,
    db: DBSession,
):
    """Update a federation post holder's name/metadata and optionally sync members."""
    item = await _get_post_holder_or_404(db, post_holder_id)
    updated = await FederationPostHolderService(db).update_post_holder(
        item, body, user_id=current_user.id
    )
    await AuditService(db).log(
        AuditAction.FEDERATION_POST_HOLDER_UPDATE,
        user_id=current_user.id,
        entity_type="federation_post_holder",
        entity_id=updated.id,
        details={"name": updated.name, "member_count": len(updated.members)},
    )
    await db.flush()
    refreshed = await _get_post_holder_or_404(db, updated.id)
    return ok(
        "Federation post holder updated successfully",
        FederationPostHolderOut.model_validate(refreshed),
    )


@router.delete("/{post_holder_id}", dependencies=[DELETE])
async def delete_federation_post_holder(
    post_holder_id: UUID,
    current_user: CurrentUser,
    db: DBSession,
):
    """Soft-delete a federation post holder and all its members."""
    item = await _get_post_holder_or_404(db, post_holder_id)
    await FederationPostHolderService(db).delete_post_holder(
        item, user_id=current_user.id
    )
    await AuditService(db).log(
        AuditAction.FEDERATION_POST_HOLDER_DELETE,
        user_id=current_user.id,
        entity_type="federation_post_holder",
        entity_id=item.id,
        details={"name": item.name},
    )
    await db.flush()
    return ok("Federation post holder deleted successfully")


@router.post("/{post_holder_id}/members", dependencies=[UPDATE])
async def add_federation_post_holder_member(
    post_holder_id: UUID,
    body: FederationPostHolderMemberCreate,
    current_user: CurrentUser,
    db: DBSession,
):
    """Add a single member to an existing federation post holder (JSON)."""
    item = await _get_post_holder_or_404(db, post_holder_id)
    member = await FederationPostHolderService(db).add_member(
        item, body, user_id=current_user.id
    )
    await AuditService(db).log(
        AuditAction.FEDERATION_POST_HOLDER_UPDATE,
        user_id=current_user.id,
        entity_type="federation_post_holder",
        entity_id=item.id,
        details={"added_member_id": str(member.id), "member_name": member.member_name},
    )
    await db.flush()
    await db.refresh(member)
    return created(
        "Member added to federation post holder successfully",
        FederationPostHolderMemberOut.model_validate(member),
    )


@router.post("/{post_holder_id}/members/form", dependencies=[UPDATE])
async def add_federation_post_holder_member_form(
    post_holder_id: UUID,
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
    member_name: str = Form(...),
    designation: str | None = Form(default=None),
    sort_order: int | None = Form(default=None),
    photo: UploadFile | None = File(default=None),
):
    """Add a single member with an optional profile photo upload."""
    item = await _get_post_holder_or_404(db, post_holder_id)
    try:
        payload = FederationPostHolderMemberCreate(
            member_name=member_name,
            designation=designation,
            sort_order=sort_order,
        )
    except PydanticValidationError as exc:
        raise BadRequestException(
            exc.errors()[0].get("msg", "Invalid member data"),
            "VALIDATION_ERROR",
        ) from exc

    service = FederationPostHolderService(db)
    member = await service.add_member(item, payload, user_id=current_user.id)

    if photo is not None:
        content = await photo.read()
        if content:
            await service.upload_member_photo(
                member,
                file_name=photo.filename,
                content=content,
                mime_type=photo.content_type,
                uploaded_by=current_user.id,
                ip_address=request.client.host if request.client else None,
                user_agent=request.headers.get("user-agent"),
                base_url=str(request.base_url),
            )

    await AuditService(db).log(
        AuditAction.FEDERATION_POST_HOLDER_UPDATE,
        user_id=current_user.id,
        entity_type="federation_post_holder",
        entity_id=item.id,
        details={"added_member_id": str(member.id), "member_name": member.member_name},
    )
    await db.flush()
    await db.refresh(member)
    return created(
        "Member added to federation post holder successfully",
        FederationPostHolderMemberOut.model_validate(member),
    )


@router.patch("/{post_holder_id}/members/{member_id}", dependencies=[UPDATE])
async def update_federation_post_holder_member(
    post_holder_id: UUID,
    member_id: UUID,
    body: FederationPostHolderMemberUpdate,
    current_user: CurrentUser,
    db: DBSession,
):
    """Update a single member inside a federation post holder."""
    await _get_post_holder_or_404(db, post_holder_id)
    member = await _get_member_or_404(db, post_holder_id, member_id)
    updated = await FederationPostHolderService(db).update_member(
        member, body, user_id=current_user.id
    )
    await AuditService(db).log(
        AuditAction.FEDERATION_POST_HOLDER_UPDATE,
        user_id=current_user.id,
        entity_type="federation_post_holder",
        entity_id=post_holder_id,
        details={"updated_member_id": str(updated.id)},
    )
    await db.flush()
    await db.refresh(updated)
    return ok(
        "Federation post holder member updated successfully",
        FederationPostHolderMemberOut.model_validate(updated),
    )


@router.delete("/{post_holder_id}/members/{member_id}", dependencies=[UPDATE])
async def delete_federation_post_holder_member(
    post_holder_id: UUID,
    member_id: UUID,
    current_user: CurrentUser,
    db: DBSession,
):
    """Remove a single member from a federation post holder."""
    await _get_post_holder_or_404(db, post_holder_id)
    member = await _get_member_or_404(db, post_holder_id, member_id)
    await FederationPostHolderService(db).delete_member(
        member, user_id=current_user.id
    )
    await AuditService(db).log(
        AuditAction.FEDERATION_POST_HOLDER_UPDATE,
        user_id=current_user.id,
        entity_type="federation_post_holder",
        entity_id=post_holder_id,
        details={"deleted_member_id": str(member_id)},
    )
    await db.flush()
    return ok("Federation post holder member deleted successfully")


@router.post("/{post_holder_id}/members/{member_id}/photo", dependencies=[UPDATE])
async def upload_federation_post_holder_member_photo(
    post_holder_id: UUID,
    member_id: UUID,
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
    file: UploadFile = File(...),
):
    """Upload or replace a federation post holder member's profile photo."""
    await _get_post_holder_or_404(db, post_holder_id)
    member = await _get_member_or_404(db, post_holder_id, member_id)
    content = await file.read()
    url = await FederationPostHolderService(db).upload_member_photo(
        member,
        file_name=file.filename,
        content=content,
        mime_type=file.content_type,
        uploaded_by=current_user.id,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        base_url=str(request.base_url),
    )
    await AuditService(db).log(
        AuditAction.FEDERATION_POST_HOLDER_MEMBER_PHOTO_UPLOAD,
        user_id=current_user.id,
        entity_type="federation_post_holder_member",
        entity_id=member.id,
        details={"post_holder_id": str(post_holder_id), "url": url},
    )
    await db.flush()
    await db.refresh(member)
    return created(
        "Member profile photo uploaded successfully",
        FederationPostHolderMemberOut.model_validate(member),
    )


@router.delete("/{post_holder_id}/members/{member_id}/photo", dependencies=[UPDATE])
async def delete_federation_post_holder_member_photo(
    post_holder_id: UUID,
    member_id: UUID,
    current_user: CurrentUser,
    db: DBSession,
):
    """Delete a federation post holder member's profile photo."""
    await _get_post_holder_or_404(db, post_holder_id)
    member = await _get_member_or_404(db, post_holder_id, member_id)
    await FederationPostHolderService(db).remove_member_photo(member)
    await AuditService(db).log(
        AuditAction.FEDERATION_POST_HOLDER_UPDATE,
        user_id=current_user.id,
        entity_type="federation_post_holder_member",
        entity_id=member.id,
        details={"post_holder_id": str(post_holder_id), "removed_photo": True},
    )
    await db.flush()
    await db.refresh(member)
    return ok(
        "Member profile photo deleted successfully",
        FederationPostHolderMemberOut.model_validate(member),
    )
