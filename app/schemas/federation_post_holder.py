from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _clean_required_text(value: str, field_label: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_label} cannot be blank")
    return cleaned


def _clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class FederationPostHolderMemberCreate(BaseModel):
    member_name: str = Field(..., min_length=1, max_length=255)
    designation: str | None = Field(default=None, max_length=255)
    profile_photo_url: str | None = None
    sort_order: int | None = None

    @field_validator("member_name")
    @classmethod
    def _validate_member_name(cls, v: str) -> str:
        return _clean_required_text(v, "member_name")

    @field_validator("designation", "profile_photo_url")
    @classmethod
    def _normalize_optional(cls, v: str | None) -> str | None:
        return _clean_optional_text(v)


class FederationPostHolderMemberFormItem(FederationPostHolderMemberCreate):
    """Member item parsed from ``members_json`` in multipart ``/form`` requests."""

    photo_index: int | None = Field(default=None, ge=0)


class FederationPostHolderMemberSyncItem(FederationPostHolderMemberCreate):
    """Member item accepted by ``PATCH /federation-post-holders/{id}``."""

    id: UUID | None = None


class FederationPostHolderMemberUpdate(BaseModel):
    member_name: str | None = Field(default=None, min_length=1, max_length=255)
    designation: str | None = Field(default=None, max_length=255)
    profile_photo_url: str | None = None
    sort_order: int | None = None

    @field_validator("member_name")
    @classmethod
    def _validate_member_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _clean_required_text(v, "member_name")

    @field_validator("designation", "profile_photo_url")
    @classmethod
    def _normalize_optional(cls, v: str | None) -> str | None:
        return _clean_optional_text(v)


class FederationPostHolderMemberOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    federation_post_holder_id: UUID
    member_name: str
    designation: str | None = None
    profile_photo_url: str | None = None
    profile_photo_thumb_url: str | None = None
    sort_order: int
    created_at: datetime
    updated_at: datetime


class FederationPostHolderCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    sort_order: int = 0
    is_active: bool = True
    members: list[FederationPostHolderMemberCreate] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        return _clean_required_text(v, "name")


class FederationPostHolderUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    sort_order: int | None = None
    is_active: bool | None = None
    members: list[FederationPostHolderMemberSyncItem] | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _clean_required_text(v, "name")


class FederationPostHolderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    sort_order: int
    is_active: bool
    member_count: int = 0
    members: list[FederationPostHolderMemberOut] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _set_member_count(self) -> FederationPostHolderOut:
        self.member_count = len(self.members)
        return self
