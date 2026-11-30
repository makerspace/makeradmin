from datetime import datetime
from unittest.mock import MagicMock, patch
from uuid import uuid4

import core.models
import membership.models
import messages.models
from service.db import db_session
from test_aid.test_base import FlaskTestBase

from multiaccessy.accessy import AccessySession, AccessyUser


class MemberIdFromAccessyIdTest(FlaskTestBase):
    models = [membership.models, messages.models, core.models]

    def _lookup(self, phone: str) -> int | None:
        session = AccessySession()
        user = AccessyUser(id=uuid4(), firstName="First", lastName="Last", application=False, msisdn=phone)
        uncached = MagicMock()
        uncached.get.return_value = None
        with (
            patch.object(session, "get_user_details", return_value=user),
            patch("multiaccessy.accessy.redis_connection", uncached),
        ):
            return session.get_member_id_from_accessy_id(user.id)

    def test_finds_member_by_phone(self) -> None:
        member = self.db.create_member()

        self.assertEqual(self._lookup(member.phone), member.member_id)

    def test_skips_deleted_member_sharing_the_phone_number(self) -> None:
        retired = self.db.create_member()
        current = self.db.create_member(phone=retired.phone)
        retired.deleted_at = datetime(2026, 1, 1)
        db_session.commit()

        self.assertEqual(self._lookup(current.phone), current.member_id)

    def test_deleted_member_alone_is_not_found(self) -> None:
        member = self.db.create_member()
        member.deleted_at = datetime(2026, 1, 1)
        db_session.commit()

        self.assertIsNone(self._lookup(member.phone))
