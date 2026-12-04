from __future__ import annotations

import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestException, NotFoundException
from app.models.federation_post_holder import (
    FederationPostHolder,
    FederationPostHolderMember,
)
from app.repositories.federation_post_holder_repository import (
    FederationPostHolderMemberRepository,
    FederationPostHolderRepository,
)
from app.repositories.media_repository import MediaRepository
from app.schemas.federation_post_holder import (
    FederationPostHolderCreate,
    FederationPostHolderMemberCreate,
    FederationPostHolderMemberSyncItem,
    FederationPostHolderMemberUpdate,
    FederationPostHolderUpdate,
)
from app.services.media_service import MediaService
from app.services.media_storage import StorageBackend, get_storage
from app.utils.file_upload import (
    MAX_IMAGE_SIZE,
    MIME_SUFFIX,
    validate_image_upload,
)

logger = logging.getLogger(__name__)

MEMBER_PHOTO_OBJECT_KEY_TEMPLATE = (
    "federation-post-holders/{post_holder_id}/members/{member_id}/{unique}{suffix}"
)


class FederationPostHolderService:
    def __init__(
        self,
        session: AsyncSession,
        storage: StorageBackend | None = None,
    ):
        self.session = session
        self.storage = storage or get_storage()
        self.repo = FederationPostHolderRepository(session)
        self.member_repo = FederationPostHolderMemberRepository(session)
        self.media_repo = MediaRepository(session)

    async def create_post_holder(
        self,
        payload: FederationPostHolderCreate,
        *,
        user_id: uuid.UUID,
        photo_uploads: dict[int, tuple[str | None, bytes, str | None]] | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        base_url: str | None = None,
    ) -> FederationPostHolder:
        post_holder = FederationPostHolder(
            name=payload.name,
            sort_order=payload.sort_order,
            is_active=payload.is_active,
            created_by=user_id,
            updated_by=user_id,
        )
        self.session.add(post_holder)
        await self.session.flush()

        created_members: list[FederationPostHolderMember] = []
        for idx, member_in in enumerate(payload.members):
            member = FederationPostHolderMember(
                federation_post_holder_id=post_holder.id,
                member_name=member_in.member_name,
                designation=member_in.designation,
                profile_photo_url=member_in.profile_photo_url,
                profile_photo_thumb_url=member_in.profile_photo_url,
                sort_order=(
                    member_in.sort_order if member_in.sort_order is not None else idx
                ),
                created_by=user_id,
                updated_by=user_id,
            )
            self.session.add(member)
            created_members.append(member)

        await self.session.flush()

        if photo_uploads:
            for idx, member in enumerate(created_members):
                upload = photo_uploads.get(idx)
                if upload is None:
                    continue
                file_name, content, mime_type = upload
                if not content:
                    continue
                await self.upload_member_photo(
                    member,
                    file_name=file_name,
                    content=content,
                    mime_type=mime_type,
                    uploaded_by=user_id,
                    ip_address=ip_address,
                    user_agent=user_agent,
                    base_url=base_url,
                )

        refreshed = await self.repo.get_by_id(post_holder.id)
        assert refreshed is not None
        return refreshed

    async def update_post_holder(
        self,
        post_holder: FederationPostHolder,
        payload: FederationPostHolderUpdate,
        *,
        user_id: uuid.UUID,
    ) -> FederationPostHolder:
        updates = payload.model_dump(exclude_unset=True, exclude={"members"})
        for key, value in updates.items():
            if value is not None:
                setattr(post_holder, key, value)
        post_holder.updated_by = user_id

        if payload.members is not None:
            await self._sync_members(post_holder, payload.members, user_id=user_id)

        await self.session.flush()
        refreshed = await self.repo.get_by_id(post_holder.id)
        assert refreshed is not None
        return refreshed

    async def _sync_members(
        self,
        post_holder: FederationPostHolder,
        items: list[FederationPostHolderMemberSyncItem],
        *,
        user_id: uuid.UUID,
    ) -> None:
        existing_by_id = {m.id: m for m in post_holder.members if not m.is_deleted}
        keep_ids: set[uuid.UUID] = set()

        for idx, item in enumerate(items):
            sort_order = item.sort_order if item.sort_order is not None else idx
            if item.id is not None:
                existing = existing_by_id.get(item.id)
                if existing is None:
                    raise NotFoundException(
                        "Federation post holder member", str(item.id)
                    )
                keep_ids.add(existing.id)
                existing.member_name = item.member_name
                existing.designation = item.designation
                existing.sort_order = sort_order
                existing.updated_by = user_id
                if item.profile_photo_url != existing.profile_photo_url:
                    await self._replace_external_photo_url(
                        existing, item.profile_photo_url
                    )
            else:
                new_member = FederationPostHolderMember(
                    federation_post_holder_id=post_holder.id,
                    member_name=item.member_name,
                    designation=item.designation,
                    profile_photo_url=item.profile_photo_url,
                    profile_photo_thumb_url=item.profile_photo_url,
                    sort_order=sort_order,
                    created_by=user_id,
                    updated_by=user_id,
                )
                self.session.add(new_member)

        for member_id, existing in existing_by_id.items():
            if member_id not in keep_ids:
                await self.delete_member(existing, user_id=user_id)

    async def delete_post_holder(
        self,
        post_holder: FederationPostHolder,
        *,
        user_id: uuid.UUID,
    ) -> None:
        for member in list(post_holder.members):
            if not member.is_deleted:
                await self.delete_member(member, user_id=user_id)
        post_holder.updated_by = user_id
        await self.repo.delete(post_holder)

    async def add_member(
        self,
        post_holder: FederationPostHolder,
        payload: FederationPostHolderMemberCreate,
        *,
        user_id: uuid.UUID,
    ) -> FederationPostHolderMember:
        next_sort = (
            payload.sort_order
            if payload.sort_order is not None
            else (max((m.sort_order for m in post_holder.members), default=-1) + 1)
        )
        member = FederationPostHolderMember(
            federation_post_holder_id=post_holder.id,
            member_name=payload.member_name,
            designation=payload.designation,
            profile_photo_url=payload.profile_photo_url,
            profile_photo_thumb_url=payload.profile_photo_url,
            sort_order=next_sort,
            created_by=user_id,
            updated_by=user_id,
        )
        self.session.add(member)
        await self.session.flush()
        await self.session.refresh(member)
        return member

    async def update_member(
        self,
        member: FederationPostHolderMember,
        payload: FederationPostHolderMemberUpdate,
        *,
        user_id: uuid.UUID,
    ) -> FederationPostHolderMember:
        data = payload.model_dump(exclude_unset=True)
        if "member_name" in data and data["member_name"] is not None:
            member.member_name = data["member_name"]
        if "designation" in data:
            member.designation = data["designation"]
        if "sort_order" in data and data["sort_order"] is not None:
            member.sort_order = data["sort_order"]
        if (
            "profile_photo_url" in data
            and data["profile_photo_url"] != member.profile_photo_url
        ):
            await self._replace_external_photo_url(member, data["profile_photo_url"])
        member.updated_by = user_id
        await self.session.flush()
        await self.session.refresh(member)
        return member

    async def delete_member(
        self,
        member: FederationPostHolderMember,
        *,
        user_id: uuid.UUID | None = None,
    ) -> None:
        await self.remove_member_photo(member)
        if user_id is not None:
            member.updated_by = user_id
        await self.member_repo.delete(member)

    async def upload_member_photo(
        self,
        member: FederationPostHolderMember,
        *,
        file_name: str | None,
        content: bytes,
        mime_type: str | None,
        uploaded_by: uuid.UUID | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        base_url: str | None = None,
    ) -> str:
        if len(content) > MAX_IMAGE_SIZE:
            max_mb = MAX_IMAGE_SIZE // (1024 * 1024)
            raise BadRequestException(
                f"Profile photo exceeds the {max_mb} MB limit",
                "PROFILE_PHOTO_TOO_LARGE",
            )
        safe_name, safe_mime = validate_image_upload(
            file_name, mime_type, content, error_code="INVALID_PROFILE_PHOTO"
        )
        object_key = MEMBER_PHOTO_OBJECT_KEY_TEMPLATE.format(
            post_holder_id=member.federation_post_holder_id,
            member_id=member.id,
            unique=uuid.uuid4().hex,
            suffix=MIME_SUFFIX[safe_mime],
        )
        previous_key = (member.profile_photo_object_key or "").strip() or None

        media = await MediaService(self.session, storage=self.storage).upload(
            owner_type="federation_post_holder_member",
            owner_id=member.id,
            file_name=safe_name,
            content=content,
            mime_type=safe_mime,
            is_public=True,
            uploaded_by=uploaded_by,
            ip_address=ip_address,
            user_agent=user_agent,
            base_url=base_url,
            object_key=object_key,
        )

        member.profile_photo_url = media.url
        member.profile_photo_thumb_url = media.thumb_url or media.url
        member.profile_photo_object_key = object_key
        await self.session.flush()

        if previous_key and previous_key != object_key:
            await self._discard_object(previous_key)
        return media.url

    async def remove_member_photo(self, member: FederationPostHolderMember) -> None:
        object_key = (member.profile_photo_object_key or "").strip() or None
        member.profile_photo_url = None
        member.profile_photo_thumb_url = None
        member.profile_photo_object_key = None
        await self.session.flush()
        if object_key:
            await self._discard_object(object_key)

    async def _replace_external_photo_url(
        self, member: FederationPostHolderMember, new_url: str | None
    ) -> None:
        previous_key = (member.profile_photo_object_key or "").strip() or None
        member.profile_photo_url = new_url
        member.profile_photo_thumb_url = new_url
        member.profile_photo_object_key = None
        await self.session.flush()
        if previous_key:
            await self._discard_object(previous_key)

    async def _discard_object(self, object_key: str) -> None:
        try:
            self.storage.delete_object(object_key)
        except Exception:
            logger.warning(
                "Could not delete media object %s", object_key, exc_info=True
            )
        media = await self.media_repo.get_by_object_key(object_key)
        if media is not None:
            await self.media_repo.delete(media)
