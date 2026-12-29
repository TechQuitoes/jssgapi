from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class EmergencyContactCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=255)
    title_hi: str | None = Field(default=None, max_length=255)
    phone_number: str = Field(min_length=1, max_length=50)
    category: str = Field(default="general", min_length=1, max_length=50)
    description: str | None = None
    description_hi: str | None = None
    is_important: bool = False
    sort_order: int = 0
    is_active: bool = True


class EmergencyContactUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str | None = Field(default=None, min_length=1, max_length=255)
    title_hi: str | None = Field(default=None, max_length=255)
    phone_number: str | None = Field(default=None, min_length=1, max_length=50)
    category: str | None = Field(default=None, min_length=1, max_length=50)
    description: str | None = None
    description_hi: str | None = None
    is_important: bool | None = None
    sort_order: int | None = None
    is_active: bool | None = None


class EmergencyContactOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    title_hi: str | None = None
    phone_number: str
    category: str
    description: str | None = None
    description_hi: str | None = None
    is_important: bool = False
    sort_order: int = 0
    is_active: bool = True
    created_at: datetime
    updated_at: datetime
