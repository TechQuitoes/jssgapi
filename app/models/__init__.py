from __future__ import annotations

from app.models.advertisement import Advertisement  # noqa: F401
from app.models.advertisement_subscription_plan import (  # noqa: F401
    AdvertisementSubscriptionPlan,
)
from app.models.app_setting import AppSetting  # noqa: F401
from app.models.audit_log import AuditLog  # noqa: F401
from app.models.base import Base  # noqa: F401
from app.models.celebration_wish_log import CelebrationWishLog  # noqa: F401
from app.models.emergency_contact import EmergencyContact  # noqa: F401
from app.models.event import Event  # noqa: F401
from app.models.event_group import EventGroup  # noqa: F401
from app.models.event_image import EventImage  # noqa: F401
from app.models.family import FamilyMember  # noqa: F401
from app.models.federation_post_holder import (  # noqa: F401
    FederationPostHolder,
    FederationPostHolderMember,
)
from app.models.fee import Fee  # noqa: F401
from app.models.geo import GeoCity, GeoDistrict, GeoState  # noqa: F401
from app.models.group import (  # noqa: F401
    DistrictGroupCounter,
    GroupIdCounter,
    GroupMemberCounter,
    MemberIdCounter,
    SocialGroup,
)
from app.models.group_payment_obligation import (  # noqa: F401
    GroupPaymentObligation,
)
from app.models.guest_advertisement_plan import (  # noqa: F401
    GuestAdvertisementPlan,
)
from app.models.jain_tirth import JainTirth  # noqa: F401
from app.models.jain_tirth_image import JainTirthImage  # noqa: F401
from app.models.location import Location  # noqa: F401
from app.models.media import Media, MediaObject  # noqa: F401
from app.models.member import Member  # noqa: F401
from app.models.member_group import (  # noqa: F401
    GroupMember,
    MemberGroupMembership,
)
from app.models.news import News  # noqa: F401
from app.models.notification import DeviceToken, Notification  # noqa: F401
from app.models.otp_code import OtpCode  # noqa: F401
from app.models.password_reset_otp import PasswordResetOtp  # noqa: F401
from app.models.payment import Payment, PaymentTransaction  # noqa: F401
from app.models.professional import ProfessionalInformation  # noqa: F401
from app.models.receipt import Receipt, ReceiptCounter  # noqa: F401
from app.models.trustee import Trustee  # noqa: F401
from app.models.user import Permission, Role, RolePermission, User  # noqa: F401
from app.models.webhook_event import WebhookEvent  # noqa: F401
from app.models.search_hooks import register_search_hooks  # noqa: F401

register_search_hooks()

