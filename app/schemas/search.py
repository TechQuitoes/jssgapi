from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.schemas.advertisement import AdvertisementOut
from app.schemas.event import EventOut
from app.schemas.group import GroupAdminOut, SocialGroupOut
from app.schemas.group_payment import GroupObligationOut
from app.schemas.jain_tirth import JainTirthOut
from app.schemas.member import MemberListItemOut
from app.schemas.payment import ContributionHistoryItem
from app.schemas.trustee import MemberTrusteeOut


class SearchPagination(BaseModel):
    page: int
    page_size: int
    total: int
    total_pages: int


class MemberSearchSection(BaseModel):
    items: list[MemberListItemOut]
    pagination: SearchPagination


class GroupSearchItemOut(SocialGroupOut):
    """A group hit: the stored group plus its location name and member count."""

    model_config = ConfigDict(from_attributes=True)

    location_name: str | None = None
    member_count: int = 0


# SocialGroupOut inherits `admins: list[GroupAdminOut]`, whose forward reference
# resolves against the module that *defines* the subclass. Subclassing here puts
# the field in this module's namespace, so it is resolved explicitly.
GroupSearchItemOut.model_rebuild(
    _types_namespace={"GroupAdminOut": GroupAdminOut},
)


class GroupSearchSection(BaseModel):
    items: list[GroupSearchItemOut]
    pagination: SearchPagination


class JainTirthSearchSection(BaseModel):
    items: list[JainTirthOut]
    pagination: SearchPagination


class EventSearchSection(BaseModel):
    items: list[EventOut]
    pagination: SearchPagination


class AdvertisementSearchSection(BaseModel):
    items: list[AdvertisementOut]
    pagination: SearchPagination


class ContributionSearchSection(BaseModel):
    items: list[ContributionHistoryItem]
    pagination: SearchPagination


class FeePaymentSearchSection(BaseModel):
    items: list[GroupObligationOut]
    pagination: SearchPagination


class TrusteeSearchSection(BaseModel):
    items: list[MemberTrusteeOut]
    pagination: SearchPagination


class SearchData(BaseModel):
    members: MemberSearchSection | None = None
    groups: GroupSearchSection | None = None
    jain_tirths: JainTirthSearchSection | None = None
    events: EventSearchSection | None = None
    advertisements: AdvertisementSearchSection | None = None
    contributions: ContributionSearchSection | None = None
    fee_payments: FeePaymentSearchSection | None = None
    trustees: TrusteeSearchSection | None = None


class SearchQuery(BaseModel):
    q: str
    type: str
    group_id: UUID | None = None
    group_name: str | None = None
    location: str | None = None
    status: str | None = None
    billing_period: str | None = None
