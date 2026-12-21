from __future__ import annotations

import json
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.notification_service import create_payment_notification


@pytest.mark.asyncio
async def test_create_payment_notification_member_and_admin_db_only():
    """Verify that on payment/contribution:
    a) Member receives DB confirmation: 'आपका ₹X का सहयोग सफलतापूर्वक प्राप्त हुआ, धन्यवाद!'
    b) Admin DB alert is created: '₹X का नया सहयोग प्राप्त हुआ - {donor_name}'
    c) No FCM push calls are triggered.
    """
    session = AsyncMock()
    session.add = MagicMock()
    member_user_id = uuid.uuid4()
    group_id = uuid.uuid4()

    notif = await create_payment_notification(
        session,
        category="contribution",
        amount=Decimal("501.00"),
        group_id=group_id,
        donor_name="Pankaj Jain",
        group_name="Indore Mandal",
        purpose="Mandir Seva",
        receipt_no="pay_contrib_45678",
        order_id="order_contrib_98765",
        recipient_id=member_user_id,
    )

    assert notif is not None
    assert session.add.call_count == 2
    assert session.flush.call_count >= 1

    member_notif = session.add.call_args_list[0][0][0]
    admin_notif = session.add.call_args_list[1][0][0]

    assert member_notif.recipient_id == member_user_id
    assert member_notif.notification_type == "CONTRIBUTION"
    assert member_notif.title == "सहयोग प्राप्त हुआ"
    assert "आपका ₹501 का सहयोग सफलतापूर्वक प्राप्त हुआ, धन्यवाद!" in member_notif.body
    assert json.loads(member_notif.data)["target"] == "member"

    assert admin_notif.recipient_id is None
    assert admin_notif.notification_type == "CONTRIBUTION"
    assert admin_notif.title == "नया सहयोग प्राप्त हुआ"
    assert "₹501 का नया सहयोग प्राप्त हुआ - Pankaj Jain (Indore Mandal)" in admin_notif.body
    admin_data = json.loads(admin_notif.data)
    assert admin_data["target"] == "admin"
    assert admin_data["group_id"] == str(group_id)


@pytest.mark.asyncio
async def test_create_payment_notification_does_not_touch_firebase():
    """Verify Firebase messaging is never imported or invoked when creating payment notifications."""
    session = AsyncMock()
    session.add = MagicMock()
    mock_exec = MagicMock()
    mock_exec.scalar_one_or_none.return_value = None
    session.execute.return_value = mock_exec

    with patch("firebase_admin.messaging.send", create=True) as mock_fcm_send:
        notif = await create_payment_notification(
            session,
            category="group_payment",
            amount=Decimal("2500.00"),
            group_id=uuid.uuid4(),
            donor_name="Indore Admin",
            group_name="Indore Main",
            receipt_no="JSSG/FEE/26-27/0002",
            recipient_id=uuid.uuid4(),
        )
        assert notif is not None
        assert session.add.call_count == 2
        assert mock_fcm_send.call_count == 0
