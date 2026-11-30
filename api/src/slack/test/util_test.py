from unittest.mock import MagicMock

import core.models
import membership.models
import messages.models
from membership.models import SlackEmailOverride
from service.db import db_session
from service.error import BadRequest
from slack_sdk.errors import SlackApiError
from test_aid.test_base import FlaskTestBase

from slack.util import member_from_slack_user_id


def _slack_client_with_email(email: str) -> MagicMock:
    client = MagicMock()
    client.users_info.return_value = {"user": {"profile": {"email": email}}}
    return client


class MemberFromSlackUserIdTest(FlaskTestBase):
    models = [membership.models, messages.models, core.models]

    def _add_override(self, member_id: int, slack_email: str) -> None:
        db_session.add(SlackEmailOverride(member_id=member_id, slack_email=slack_email))
        db_session.commit()

    def test_matches_member_email(self) -> None:
        member = self.db.create_member()

        found = member_from_slack_user_id(_slack_client_with_email(member.email), "U1")

        assert found is not None
        self.assertEqual(found.member_id, member.member_id)

    def test_matches_slack_email_override(self) -> None:
        # Regression: replies from members whose Slack email differs from their
        # member email were rejected with "Member not found".
        member = self.db.create_member()
        slack_email = f"slack-{member.email}"
        self._add_override(member.member_id, slack_email)

        found = member_from_slack_user_id(_slack_client_with_email(slack_email), "U1")

        assert found is not None
        self.assertEqual(found.member_id, member.member_id)

    def test_override_wins_over_another_members_email(self) -> None:
        email_owner = self.db.create_member()
        slack_owner = self.db.create_member()
        self._add_override(slack_owner.member_id, email_owner.email)

        found = member_from_slack_user_id(_slack_client_with_email(email_owner.email), "U1")

        assert found is not None
        self.assertEqual(found.member_id, slack_owner.member_id)

    def test_unknown_email_returns_none(self) -> None:
        self.db.create_member()

        found = member_from_slack_user_id(_slack_client_with_email("nobody@example.com"), "U1")

        self.assertIsNone(found)

    def test_slack_api_error_is_bad_request(self) -> None:
        client = MagicMock()
        client.users_info.side_effect = SlackApiError("failed", {"error": "user_not_found"})

        with self.assertRaises(BadRequest):
            member_from_slack_user_id(client, "U1")
