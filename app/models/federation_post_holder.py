from __future__ import annotations

import uuid

from sqlalchemy import Boolean, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, SoftDeleteMixin, TimestampMixin, UUIDPrimaryKeyMixin


class FederationPostHolder(
    Base, UUIDPrimaryKeyMixin, TimestampMixin, SoftDeleteMixin
):
    """Independent Federation Post Holder heading/group containing multiple members."""

    __tablename__ = "federation_post_holders"

    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    sort_order: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )

    members: Mapped[list[FederationPostHolderMember]] = relationship(
        back_populates="post_holder",
        primaryjoin=(
            "and_(FederationPostHolder.id == "
            "FederationPostHolderMember.federation_post_holder_id, "
            "FederationPostHolderMember.is_deleted.is_(False))"
        ),
        order_by=(
            "[FederationPostHolderMember.sort_order, "
            "FederationPostHolderMember.created_at]"
        ),
        lazy="selectin",
    )

    def __repr__(self) -> str:
        return f"<FederationPostHolder {self.name}>"


class FederationPostHolderMember(
    Base, UUIDPrimaryKeyMixin, TimestampMixin, SoftDeleteMixin
):
    """A member entry belonging to a Federation Post Holder."""

    __tablename__ = "federation_post_holder_members"

    federation_post_holder_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("federation_post_holders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    member_name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    designation: Mapped[str | None] = mapped_column(String(255), nullable=True)
    profile_photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    profile_photo_thumb_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    profile_photo_object_key: Mapped[str | None] = mapped_column(
        String(500), nullable=True
    )
    sort_order: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )

    post_holder: Mapped[FederationPostHolder] = relationship(
        back_populates="members",
        overlaps="members",
    )

    def __repr__(self) -> str:
        return f"<FederationPostHolderMember {self.member_name}>"
