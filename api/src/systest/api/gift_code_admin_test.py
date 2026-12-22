from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from threading import Barrier, Event, Thread
from time import sleep
from typing import Any, Optional
from unittest.mock import patch
from uuid import uuid4

from core.auth import create_access_token
from core.models import AccessToken
from core.service_users import SERVICE_USERS, TEST_SERVICE_USER_ID
from membership.models import Member, Permission
from service.api_definition import WEBSHOP, WEBSHOP_EDIT
from service.db import db_session
from service.error import UnprocessableEntity
from shop.gift_code_admin import (
    GIFT_CODE_CANCELLED,
    GIFT_CODE_REDEEMED,
    MAX_CANCEL_NOTE_LENGTH,
    MAX_CREATE_NOTE_LENGTH,
    MAX_NAME_LENGTH,
    cancel_gift_code,
    create_gift_code,
    local_today,
)
from shop.models import GiftCode, Product, ProductAction, TransactionAction
from sqlalchemy import text, update
from test_aid.systest_base import ApiTest, SystestBase


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class GiftCodeTestData:
    """A package product with gift codes that are removed again, and members who can be given permissions."""

    def setUp(self) -> None:
        super().setUp()  # type: ignore[misc]
        self.category = self.db.create_category()
        self.product = self.db.create_product(category_id=self.category.id)
        db_session.commit()
        self.product_id = int(self.product.id)
        # Codes of this test start with this, and the search tests find them by it.
        self.prefix = f"GIFTADM{uuid4().hex[:10].upper()}"
        self.counter = 0

    def tearDown(self) -> None:
        db_session.rollback()
        db_session.execute(text("DELETE FROM webshop_gift_codes WHERE product_id = :id"), {"id": self.product_id})
        self.db.delete_product(self.product_id)
        self.db.delete_category(self.category.id)
        db_session.commit()
        super().tearDown()  # type: ignore[misc]

    def add_code(self, **kwargs: Any) -> GiftCode:
        self.counter += 1
        values: dict[str, Any] = dict(
            code=f"{self.prefix}{self.counter:02d}",
            product_id=self.product_id,
            source=GiftCode.Source.admin,
            valid_until=self.date(30),
            price_paid=Decimal("0"),
        )
        values.update(kwargs)
        gift_code = GiftCode(**values)
        db_session.add(gift_code)
        db_session.commit()
        db_session.refresh(gift_code)
        return gift_code

    def stored(self, gift_code_id: int) -> GiftCode:
        db_session.expire_all()
        return db_session.get(GiftCode, gift_code_id)


class GiftCodeTokens:
    """Members with one of the webshop permissions each."""

    @classmethod
    def token_with_permission(cls, permission: str) -> tuple[Member, str]:
        member = cls.db.create_member()
        group = cls.db.create_group()
        group.members.append(member)
        group.permissions.append(db_session.query(Permission).filter_by(permission=permission).one())
        token = create_access_token("", "", member.member_id)["access_token"]
        db_session.commit()
        return member, token

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()  # type: ignore[misc]
        _, cls.view_token = cls.token_with_permission(WEBSHOP)
        edit_member, cls.edit_token = cls.token_with_permission(WEBSHOP_EDIT)
        cls.edit_member_id = int(edit_member.member_id)


class GiftCodeAdminApiTest(GiftCodeTokens, GiftCodeTestData, ApiTest):
    """The routes, with the permissions they need, against MySQL."""

    def cancel(self, gift_code_id: int, note: Any = "Refunded in Stripe", **kwargs: Any):
        return self.post(f"/webshop/gift_code/{gift_code_id}/cancel", {"note": note}, **kwargs)

    def search(self, token: Optional[str] = None, **body: Any):
        """The list: search, filter, sort and paging are in the body, so a code is never in the address."""
        return self.post("/webshop/gift_code/search", body, token=token or self.view_token)

    def list_by_prefix(self, search: Optional[str] = None, **params: Any) -> list[dict[str, Any]]:
        params["search"] = search or self.prefix
        params["page_size"] = 0
        return self.search(**params).expect(200).data

    # Permissions

    def test_list_read_and_reports_need_webshop_and_cancel_needs_webshop_edit(self) -> None:
        gift_code = self.add_code()
        routes = [
            ("post", "/webshop/gift_code/search"),
            ("get", f"/webshop/gift_code/{gift_code.id}"),
            ("get", "/webshop/gift_code/report/unused?date=2026-12-31"),
            ("get", "/webshop/gift_code/report/lab_access_over_limit"),
        ]
        for method, url in routes:
            with self.subTest(url=url):
                self.request(method, url, token=self.view_token).expect(200)
                self.request(method, url, token=self.edit_token).expect(403)

        self.cancel(gift_code.id, token=self.view_token).expect(403)
        self.assertEqual(GiftCode.Status.active, self.stored(gift_code.id).status)

        self.cancel(gift_code.id, token=self.edit_token).expect(200)
        self.assertEqual(GiftCode.Status.cancelled, self.stored(gift_code.id).status)

    def test_service_accounts_except_the_test_user_are_refused_on_every_route(self) -> None:
        gift_code = self.add_code()
        others = [u for u in SERVICE_USERS if u.id != TEST_SERVICE_USER_ID]
        self.assertIn("multiaccess-program", [u.name for u in others])
        routes = [
            ("post", "/webshop/gift_code/search", None),
            ("get", f"/webshop/gift_code/{gift_code.id}", None),
            ("post", f"/webshop/gift_code/{gift_code.id}/cancel", {"note": "Refunded"}),
            ("get", "/webshop/gift_code/report/unused?date=2026-12-31", None),
            ("get", "/webshop/gift_code/report/lab_access_over_limit", None),
        ]
        for service_user in others:
            access_token = db_session.query(AccessToken).filter_by(user_id=service_user.id).one_or_none()
            if access_token is None:
                continue  # not present in this setup
            token = str(access_token.access_token)
            for method, url, body in routes:
                with self.subTest(service_user=service_user.name, url=url):
                    response = self.request(method, url, token=token, json=body)
                    response.expect(403)
                    self.assertNotIn(gift_code.code, response.response.text)
        db_session.rollback()
        self.assertEqual(GiftCode.Status.active, self.stored(gift_code.id).status)
        self.assertIsNone(self.stored(gift_code.id).cancelled_at)

    def test_the_multiaccess_program_token_exists_and_has_the_webshop_permission(self) -> None:
        # Without this the test above would pass by finding no token to try.
        multiaccess = next(u for u in SERVICE_USERS if u.name == "multiaccess-program")
        access_token = db_session.query(AccessToken).filter_by(user_id=multiaccess.id).one()
        self.get("/webshop/transaction", dict(page_size=1), token=str(access_token.access_token)).expect(200)

    def test_the_test_service_user_may_use_the_routes(self) -> None:
        gift_code = self.add_code()

        self.post("/webshop/gift_code/search", {}).expect(200)
        self.get(f"/webshop/gift_code/{gift_code.id}").expect(200, data__id=gift_code.id)
        self.get("/webshop/gift_code/report/lab_access_over_limit").expect(200)

    def test_a_code_is_never_taken_from_the_address(self) -> None:
        gift_code = self.add_code()

        # There is no list by GET, so a client that still sends the search that way gets nothing.
        response = self.get("/webshop/gift_code", dict(search=gift_code.code), token=self.view_token).expect(405)
        self.assertNotIn(gift_code.code, response.response.text)
        # The search refuses a query string, and does not repeat it.
        response = self.request(
            "post", "/webshop/gift_code/search", token=self.view_token, params=dict(search=gift_code.code), json={}
        ).expect(400, what="query_string")
        self.assertNotIn(gift_code.code, response.response.text)

    # List

    def test_list_is_newest_first_with_package_and_who_redeemed(self) -> None:
        member = self.db.create_member(firstname=f"Rik{uuid4().hex[:8]}", lastname="Receiver")
        db_session.commit()
        old = self.add_code(created_at=datetime(2026, 12, 1, 10, 0))
        new = self.add_code(
            created_at=datetime(2026, 12, 30, 10, 0),
            status=GiftCode.Status.redeemed,
            redeemed_by_member_id=member.member_id,
            redeemed_at=datetime(2027, 1, 5, 12, 30),
            price_paid=Decimal("1499.50"),
            buyer_name="Bea Buyer",
            buyer_email="bea@example.com",
            giver_name="Bea",
            receiver_name="Rik",
        )

        rows = self.list_by_prefix()

        self.assertEqual([new.id, old.id], [r["id"] for r in rows])
        self.assertEqual(self.product.name, rows[0]["product_name"])
        self.assertEqual(member.firstname, rows[0]["redeemed_by_firstname"])
        self.assertEqual("Receiver", rows[0]["redeemed_by_lastname"])
        self.assertEqual("2027-01-05T12:30:00+00:00", rows[0]["redeemed_at"])
        self.assertEqual("1499.50", rows[0]["price_paid"])
        self.assertEqual(
            ("redeemed", "Bea Buyer", "bea@example.com", "Bea", "Rik", False),
            tuple(
                rows[0][k] for k in ("status", "buyer_name", "buyer_email", "giver_name", "receiver_name", "expired")
            ),
        )
        self.assertIsNone(rows[1]["redeemed_by_firstname"])

    def test_search_finds_a_code_typed_with_or_without_hyphens_in_any_case(self) -> None:
        gift_code = self.add_code(code=f"{self.prefix}AB12CD34")
        self.add_code()

        typed = f"{self.prefix[:4]}-{self.prefix[4:8]}-{self.prefix[8:]}-ab12-cd34"
        for search in (typed, typed.lower(), typed.replace("-", " "), typed.replace("-", "").lower(), "ab12cd34"):
            with self.subTest(search=search):
                rows = self.search(search=search).expect(200).data
                self.assertEqual([gift_code.id], [r["id"] for r in rows])

    def test_search_by_names_and_email_ignores_case_and_matches_non_ascii(self) -> None:
        key = uuid4().hex[:10]
        buyer = self.add_code(buyer_name=f"Åsa{key}", buyer_email=f"Asa.{key}@Example.com")
        giver = self.add_code(giver_name=f"Örjan{key}")
        receiver = self.add_code(receiver_name=f"Ödmjuk{key}")
        self.add_code(buyer_name=f"Other{key}")

        def ids(search: str) -> list[int]:
            return sorted(r["id"] for r in self.search(search=search).expect(200).data)

        self.assertEqual([buyer.id], ids(f"åsa{key}"))
        self.assertEqual([buyer.id], ids(f"ÅSA{key}"))
        self.assertEqual([buyer.id], ids(f"asa.{key}@example.com"))
        self.assertEqual([giver.id], ids(f"örjan{key}"))
        self.assertEqual([receiver.id], ids(f"ödmjuk{key}"))
        self.assertEqual([], ids(f"nobody{key}"))

    def test_status_filter(self) -> None:
        active = self.add_code()
        redeemed = self.add_code(status=GiftCode.Status.redeemed)
        cancelled = self.add_code(status=GiftCode.Status.cancelled)

        for status, expected in (("active", active), ("redeemed", redeemed), ("cancelled", cancelled)):
            with self.subTest(status=status):
                self.assertEqual([expected.id], [r["id"] for r in self.list_by_prefix(status=status)])
        self.assertEqual(3, len(self.list_by_prefix()))
        self.search(status="expired").expect(422)

    def test_an_unknown_sort_column_is_refused_without_repeating_it(self) -> None:
        gift_code = self.add_code()

        for sort_by in (gift_code.code, "GIFT-AB12-CD34", "åäö", "x" * 300):
            with self.subTest(sort_by=sort_by[:20]):
                response = self.search(sort_by=sort_by).expect(422, fields="sort_by")
                self.assertNotIn(sort_by, response.response.text)
        self.search(sort_by=5).expect(422, fields="sort_by")
        self.search(search={"code": gift_code.code}).expect(422, fields="search")

    def test_a_bad_status_order_or_paging_value_is_refused_without_repeating_it(self) -> None:
        gift_code = self.add_code()

        for name in ("status", "sort_order", "page", "page_size"):
            for value in (gift_code.code, "GIFT-AB12-CD34", "åäö", "x" * 300, {"code": gift_code.code}):
                with self.subTest(name=name, value=str(value)[:20]):
                    response = self.search(**{name: value}).expect(422, fields=name, what="bad_value")
                    self.assertNotIn(gift_code.code, response.response.text)
                    self.assertNotIn("AB12", response.response.text)
                    self.assertNotIn("åäö", response.response.text)
                    self.assertNotIn("xxxx", response.response.text)

    def test_read_one_code_and_an_unknown_one(self) -> None:
        gift_code = self.add_code(note="Gift for Rik")

        self.get(f"/webshop/gift_code/{gift_code.id}", token=self.view_token).expect(
            200,
            data__id=gift_code.id,
            data__code=gift_code.code,
            data__note="Gift for Rik",
            data__product_name=self.product.name,
        )
        self.get(f"/webshop/gift_code/{gift_code.id + 1000000}", token=self.view_token).expect(404)

    # Cancel

    def test_cancel_stores_who_when_and_the_note(self) -> None:
        gift_code = self.add_code()
        before = utc_now()

        self.cancel(gift_code.id, "Refunded in Stripe", token=self.edit_token).expect(
            200,
            data__status="cancelled",
            data__note="Refunded in Stripe",
            data__cancelled_by_member_id=self.edit_member_id,
        )

        stored = self.stored(gift_code.id)
        self.assertEqual(GiftCode.Status.cancelled, stored.status)
        self.assertEqual(self.edit_member_id, stored.cancelled_by_member_id)
        self.assertLessEqual(before - timedelta(seconds=2), stored.cancelled_at)
        self.assertLessEqual(stored.cancelled_at, utc_now() + timedelta(seconds=2))
        self.assertEqual("Refunded in Stripe", stored.note)

    def test_cancel_with_the_service_token_records_no_member(self) -> None:
        gift_code = self.add_code()

        self.cancel(gift_code.id).expect(200, data__status="cancelled")

        self.assertIsNone(self.stored(gift_code.id).cancelled_by_member_id)

    def test_a_cancelled_code_cannot_be_cancelled_again_and_keeps_the_first_cancel(self) -> None:
        gift_code = self.add_code()
        self.cancel(gift_code.id, "First reason", token=self.edit_token).expect(200)

        response = self.cancel(gift_code.id, "Second reason", token=self.edit_token).expect(
            422, what=GIFT_CODE_CANCELLED
        )

        self.assertNotIn(gift_code.code, response.response.text)
        self.assertEqual("First reason", self.stored(gift_code.id).note)

    def test_a_redeemed_code_cannot_be_cancelled(self) -> None:
        member = self.db.create_member()
        db_session.commit()
        gift_code = self.add_code(
            status=GiftCode.Status.redeemed, redeemed_by_member_id=member.member_id, redeemed_at=utc_now()
        )

        response = self.cancel(gift_code.id, token=self.edit_token).expect(422, what=GIFT_CODE_REDEEMED)

        self.assertNotIn(gift_code.code, response.response.text)
        stored = self.stored(gift_code.id)
        self.assertEqual(GiftCode.Status.redeemed, stored.status)
        self.assertIsNone(stored.cancelled_at)

    def test_an_expired_code_cannot_be_cancelled_but_one_that_is_still_valid_can(self) -> None:
        expired = self.add_code(valid_until=self.date(-3))
        later = self.add_code(valid_until=self.date(3))

        self.cancel(expired.id, token=self.edit_token).expect(422, what="expired")
        self.cancel(later.id, token=self.edit_token).expect(200)

        self.assertEqual(GiftCode.Status.active, self.stored(expired.id).status)

    def test_a_note_is_required(self) -> None:
        gift_code = self.add_code()

        for note in ("", "   "):
            with self.subTest(note=note):
                self.cancel(gift_code.id, note, token=self.edit_token).expect(422, what="required")
        self.post(f"/webshop/gift_code/{gift_code.id}/cancel", {}, token=self.edit_token).expect(400, what="required")
        self.assertEqual(GiftCode.Status.active, self.stored(gift_code.id).status)

    def test_a_note_that_is_not_text_is_refused_and_nothing_is_stored(self) -> None:
        gift_code = self.add_code()

        for note in ({}, {"a": "b"}, [], ["Refunded"], 12, 0, 1.5, True, False):
            with self.subTest(note=note):
                self.cancel(gift_code.id, note, token=self.edit_token).expect(422, fields="note")
                stored = self.stored(gift_code.id)
                self.assertEqual(GiftCode.Status.active, stored.status)
                self.assertIsNone(stored.note)
                self.assertIsNone(stored.cancelled_at)
        self.cancel(gift_code.id, None, token=self.edit_token).expect(400, what="required")
        self.assertEqual(GiftCode.Status.active, self.stored(gift_code.id).status)

    def test_cancelled_at_is_whole_seconds_so_mysql_does_not_round_it_into_the_next_day(self) -> None:
        class JustBeforeMidnight(datetime):
            """23:59:59.6 in Stockholm on 31 December 2001, which MySQL rounds up to 00:00:00 on 1 January."""

            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return datetime(2001, 12, 31, 22, 59, 59, 600000, tzinfo=tz)

        member = self.db.create_member()
        gift_code = self.add_code(
            created_at=datetime(2001, 11, 1), valid_until=date(2999, 1, 1), price_paid=Decimal("1000.00")
        )
        db_session.commit()

        with patch("shop.gift_code_admin.datetime", JustBeforeMidnight):
            cancel_gift_code(gift_code.id, "Refunded", int(member.member_id))
            db_session.commit()

        self.assertEqual(datetime(2001, 12, 31, 22, 59, 59), self.stored(gift_code.id).cancelled_at)
        # It was cancelled before the end of 31 December, so it was not unused at the end of that day.
        report = self.get("/webshop/gift_code/report/unused", dict(date="2001-12-31"), token=self.view_token).data
        self.assertNotIn(gift_code.id, [c["id"] for c in report["valid"]["codes"] + report["expired"]["codes"]])
        report = self.get("/webshop/gift_code/report/unused", dict(date="2001-12-30"), token=self.view_token).data
        self.assertIn(gift_code.id, [c["id"] for c in report["valid"]["codes"]])

    def test_the_longest_note_is_stored_and_a_longer_one_is_refused(self) -> None:
        accepted = self.add_code()
        refused = self.add_code()
        longest = "å" * (MAX_CANCEL_NOTE_LENGTH - 2) + "🎁🎁"

        self.cancel(accepted.id, longest, token=self.edit_token).expect(200)
        self.cancel(refused.id, longest + "x", token=self.edit_token).expect(422, what="bad_value")

        self.assertEqual(longest, self.stored(accepted.id).note)
        self.assertEqual(GiftCode.Status.active, self.stored(refused.id).status)

    def test_cancel_an_unknown_code(self) -> None:
        self.cancel(999999999, token=self.edit_token).expect(404)

    # Reports

    def test_unused_on_a_date_in_two_groups_with_totals(self) -> None:
        day = "2001-12-31"
        created = datetime(2001, 11, 1)
        valid = self.add_code(created_at=created, valid_until=date(2002, 6, 30), price_paid=Decimal("1750.00"))
        self.add_code(created_at=created, valid_until=date(2002, 6, 30), price_paid=Decimal("0.10"))
        expired = self.add_code(created_at=created, valid_until=date(2001, 6, 30), price_paid=Decimal("400"))
        # Not unused on that date: redeemed before it, or created after it.
        member = self.db.create_member()
        db_session.commit()
        self.add_code(
            created_at=created,
            status=GiftCode.Status.redeemed,
            redeemed_by_member_id=member.member_id,
            redeemed_at=datetime(2001, 12, 1),
        )
        self.add_code(created_at=datetime(2002, 1, 1))

        report = self.get("/webshop/gift_code/report/unused", dict(date=day), token=self.view_token).expect(200).data

        self.assertEqual(day, report["date"])
        mine = lambda group: [c for c in report[group]["codes"] if c["code"].startswith(self.prefix)]
        self.assertEqual(valid.id, mine("valid")[0]["id"])
        self.assertEqual(2, len(mine("valid")))
        self.assertEqual([expired.id], [c["id"] for c in mine("expired")])
        # Codes of other tests were created now, so only these three exist on that date.
        self.assertEqual((2, "1750.10"), (report["valid"]["count"], report["valid"]["total_price_paid"]))
        self.assertEqual((1, "400.00"), (report["expired"]["count"], report["expired"]["total_price_paid"]))

    def test_unused_report_needs_a_valid_date(self) -> None:
        self.get("/webshop/gift_code/report/unused", token=self.view_token).expect(400)
        self.get("/webshop/gift_code/report/unused", dict(date="31/12/2026"), token=self.view_token).expect(422)

    def test_a_bad_report_date_is_not_repeated_in_the_error(self) -> None:
        gift_code = self.add_code()

        for value in (gift_code.code, "GIFT-AB12-CD34", "åäö", "x" * 300):
            with self.subTest(value=value[:20]):
                response = self.get("/webshop/gift_code/report/unused", dict(date=value), token=self.view_token)
                response.expect(422, fields="date", what="bad_value")
                self.assertNotIn("AB12", response.response.text)
                self.assertNotIn("åäö", response.response.text)
                self.assertNotIn("xxxx", response.response.text)

    def test_the_unused_report_does_not_send_the_note(self) -> None:
        self.add_code(created_at=datetime(2001, 11, 1), valid_until=date(2999, 1, 1), note="Refund to anna@example.com")

        response = self.get("/webshop/gift_code/report/unused", dict(date="2001-12-31"), token=self.view_token)

        report = response.expect(200).data
        self.assertTrue(report["valid"]["codes"])
        for code in report["valid"]["codes"] + report["expired"]["codes"]:
            self.assertNotIn("note", code)
        self.assertNotIn("anna@example.com", response.response.text)

    def redeem_with_order(self, member: Member, days: int, redeemed_at: datetime, **kwargs: Any) -> GiftCode:
        """A redeemed code and the order the redemption made, which gave `days` of lab access."""
        transaction = self.db.create_transaction(member_id=member.member_id, amount=Decimal("0.00"))
        content = self.db.create_transaction_content(
            transaction_id=transaction.id, product_id=self.product_id, amount=Decimal("0.00")
        )
        db_session.add(
            TransactionAction(
                content_id=content.id,
                action_type=ProductAction.ADD_LABACCESS_DAYS,
                value=days,
                status=TransactionAction.Status.completed,
            )
        )
        db_session.commit()
        values: dict[str, Any] = dict(
            status=GiftCode.Status.redeemed,
            redeemed_by_member_id=member.member_id,
            redeemed_at=redeemed_at,
            redeemed_transaction_id=transaction.id,
        )
        values.update(kwargs)
        return self.add_code(**values)

    def lab_access_report(self) -> dict[int, dict[str, Any]]:
        report = self.get("/webshop/gift_code/report/lab_access_over_limit", token=self.view_token).expect(200).data
        return {m["member_id"]: m for m in report["members"]}

    def test_members_with_more_than_365_days_of_lab_access_in_the_last_12_months(self) -> None:
        # The package gives 50 days now, which has nothing to do with what the orders gave.
        self.db.create_product_action(
            product_id=self.product_id, action_type=ProductAction.ADD_LABACCESS_DAYS, value=50
        )
        over = self.db.create_member()
        under_limit = self.db.create_member()
        old = self.db.create_member()
        future = self.db.create_member()
        no_order = self.db.create_member()
        db_session.commit()
        now = utc_now() - timedelta(minutes=1)
        for _ in range(2):
            self.redeem_with_order(over, 200, now)
            self.redeem_with_order(old, 200, now - timedelta(days=400))
            self.redeem_with_order(future, 200, now + timedelta(days=2))
        self.redeem_with_order(under_limit, 300, now)
        self.redeem_with_order(no_order, 340, now)
        self.add_code(status=GiftCode.Status.redeemed, redeemed_by_member_id=no_order.member_id, redeemed_at=now)

        by_member = self.lab_access_report()

        self.assertEqual(
            365, self.get("/webshop/gift_code/report/lab_access_over_limit", token=self.view_token).data["limit_days"]
        )
        self.assertEqual(400, by_member[over.member_id]["lab_access_days"])
        self.assertEqual(2, by_member[over.member_id]["gift_code_count"])
        self.assertEqual(over.member_number, by_member[over.member_id]["member_number"])
        for member in (under_limit, old, future, no_order):
            self.assertNotIn(member.member_id, by_member)

    def test_a_code_whose_order_is_gone_is_not_counted(self) -> None:
        member = self.db.create_member()
        db_session.commit()
        self.redeem_with_order(member, 400, utc_now() - timedelta(minutes=1))
        self.assertIn(member.member_id, self.lab_access_report())

        # MySQL sets the column to NULL when the order is removed (ON DELETE SET NULL).
        db_session.execute(
            text("UPDATE webshop_gift_codes SET redeemed_transaction_id = NULL WHERE redeemed_by_member_id = :id"),
            {"id": member.member_id},
        )
        db_session.commit()

        self.assertNotIn(member.member_id, self.lab_access_report())


class GiftCodeCancelRaceTest(GiftCodeTestData, SystestBase):
    """
    A cancel and a redemption (or another cancel) of the same code at the same time: the row is locked, and exactly
    one of them wins. The unit tests run on SQLite, which has no row locks.
    """

    def setUp(self) -> None:
        super().setUp()
        self.admin = self.db.create_member()
        self.redeemer = self.db.create_member()
        db_session.commit()
        self.admin_id = int(self.admin.member_id)
        self.redeemer_id = int(self.redeemer.member_id)

    def test_a_cancel_that_waits_for_a_redemption_is_refused_and_changes_nothing(self) -> None:
        gift_code_id = int(self.add_code().id)
        holding_lock = Event()
        cancel_started = Event()
        outcome: dict[str, Any] = {}

        def redeem() -> None:
            # What a redemption does first: lock the row and look at its status.
            try:
                locked = db_session.query(GiftCode).filter(GiftCode.id == gift_code_id).with_for_update().one()
                assert locked.status == GiftCode.Status.active
                holding_lock.set()
                cancel_started.wait(timeout=20)
                sleep(1)  # the cancel is now waiting for the lock
                db_session.execute(
                    update(GiftCode)
                    .where(GiftCode.id == gift_code_id)
                    .values(
                        status=GiftCode.Status.redeemed, redeemed_by_member_id=self.redeemer_id, redeemed_at=utc_now()
                    )
                )
                db_session.commit()
            except BaseException as e:
                outcome["redeem_error"] = e
                holding_lock.set()
            finally:
                db_session.remove()

        def cancel() -> None:
            try:
                holding_lock.wait(timeout=20)
                cancel_started.set()
                outcome["cancel"] = cancel_gift_code(gift_code_id, "Refunded", self.admin_id)
                db_session.commit()
            except UnprocessableEntity as e:
                outcome["cancel_refused"] = e
                db_session.rollback()
            except BaseException as e:
                outcome["cancel_error"] = e
            finally:
                db_session.remove()

        threads = [Thread(target=redeem), Thread(target=cancel)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertEqual({"cancel_refused"}, set(outcome))
        self.assertEqual(GIFT_CODE_REDEEMED, outcome["cancel_refused"].what)
        stored = self.stored(gift_code_id)
        self.assertEqual(GiftCode.Status.redeemed, stored.status)
        self.assertEqual(self.redeemer_id, stored.redeemed_by_member_id)
        self.assertIsNone(stored.cancelled_by_member_id)
        self.assertIsNone(stored.cancelled_at)
        self.assertIsNone(stored.note)

    def test_two_cancels_at_the_same_time_leave_one_winner(self) -> None:
        second_admin = self.db.create_member()
        db_session.commit()
        admin_ids = [self.admin_id, int(second_admin.member_id)]

        for attempt in range(5):
            with self.subTest(attempt=attempt):
                gift_code_id = int(self.add_code().id)
                start = Barrier(2, timeout=20)
                results: dict[int, Any] = {}

                def cancel(admin_id: int) -> None:
                    try:
                        start.wait()
                        results[admin_id] = cancel_gift_code(gift_code_id, f"note {admin_id}", admin_id)
                        db_session.commit()
                    except UnprocessableEntity as e:
                        results[admin_id] = e
                        db_session.rollback()
                    except BaseException as e:
                        results[admin_id] = e
                    finally:
                        db_session.remove()

                threads = [Thread(target=cancel, args=(admin_id,)) for admin_id in admin_ids]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=60)

                winners = [i for i, r in results.items() if isinstance(r, dict)]
                losers = [r for r in results.values() if not isinstance(r, dict)]
                self.assertEqual(1, len(winners), results)
                self.assertEqual(1, len(losers), results)
                self.assertIsInstance(losers[0], UnprocessableEntity)
                self.assertEqual(GIFT_CODE_CANCELLED, losers[0].what)
                stored = self.stored(gift_code_id)
                self.assertEqual(GiftCode.Status.cancelled, stored.status)
                self.assertEqual(winners[0], stored.cancelled_by_member_id)
                self.assertEqual(f"note {winners[0]}", stored.note)


class GiftCodeCreateApiTest(GiftCodeTokens, GiftCodeTestData, ApiTest):
    """The routes for a new code, against MySQL."""

    CREATE = "/webshop/gift_code"
    OPTIONS = "/webshop/gift_code/create_options"

    def setUp(self) -> None:
        super().setUp()
        self.product.product_metadata = {"gift_package": "access_3_months"}
        self.product.show = False
        db_session.commit()

    def body(self, **kwargs: Any) -> dict[str, Any]:
        return {"product_id": self.product_id, "valid_until": local_today().isoformat(), **kwargs}

    def create(self, token: Optional[str] = None, **kwargs: Any):
        return self.post(self.CREATE, self.body(**kwargs), token=token or self.edit_token)

    def count(self) -> int:
        db_session.rollback()
        return db_session.query(GiftCode).filter_by(product_id=self.product_id).count()

    def test_a_created_code_is_stored_and_returned_as_the_read_route_returns_it(self) -> None:
        name = "å" * MAX_NAME_LENGTH
        note = "🎁" * MAX_CREATE_NOTE_LENGTH

        created = self.create(giver_name=f" {name} ", receiver_name=" ", note=note).expect(201, status="created").data

        stored = self.stored(created["id"])
        self.assertRegex(stored.code, r"^GIFT[2-9A-HJKMNP-Z]{8}$")
        self.assertEqual(stored.code, created["code"])
        self.assertEqual((GiftCode.Status.active, GiftCode.Source.admin), (stored.status, stored.source))
        self.assertEqual((self.product_id, local_today()), (stored.product_id, stored.valid_until))
        self.assertEqual((name, None, note), (stored.giver_name, stored.receiver_name, stored.note))
        self.assertLess(abs(utc_now() - stored.created_at), timedelta(minutes=5))
        read = self.get(f"/webshop/gift_code/{created['id']}", token=self.view_token).expect(200).data
        self.assertEqual(read, created)

    def test_the_price_the_source_and_the_code_are_not_taken_from_the_client(self) -> None:
        created = self.create(price_paid="500", source="campaign", code="GIFT-MINE-2222", status="redeemed")

        stored = self.stored(created.expect(201).data["id"])
        self.assertEqual(Decimal("0.00"), stored.price_paid)
        self.assertEqual((GiftCode.Status.active, GiftCode.Source.admin), (stored.status, stored.source))
        self.assertNotEqual("GIFTMINE2222", stored.code)

    def test_both_routes_need_webshop_edit(self) -> None:
        self.create(token=self.view_token).expect(403)
        self.get(self.OPTIONS, token=self.view_token).expect(403)
        self.assertEqual(0, self.count())

        self.get(self.OPTIONS, token=self.edit_token).expect(200)
        self.create().expect(201)
        self.assertEqual(1, self.count())

    def test_an_admin_with_only_webshop_edit_gets_the_code_in_the_answer(self) -> None:
        created = self.create(token=self.edit_token).expect(201, status="created").data

        # The answer is the only place this admin can see the code: reading it needs another permission.
        self.get(f"/webshop/gift_code/{created['id']}", token=self.edit_token).expect(403)
        self.assertEqual(self.stored(created["id"]).code, created["code"])
        self.assertEqual(self.product.name, created["product_name"])
        self.assertEqual(local_today().isoformat(), created["valid_until"])

    def test_a_service_account_is_refused_also_with_the_permission(self) -> None:
        multiaccess = next(u for u in SERVICE_USERS if u.name == "multiaccess-program")
        access_token = db_session.query(AccessToken).filter_by(user_id=multiaccess.id).one()
        token = str(access_token.access_token)

        self.create(token=token).expect(403)
        self.get(self.OPTIONS, token=token).expect(403)

        self.assertEqual(0, self.count())

    def test_a_product_that_is_not_a_package_is_refused_and_not_offered(self) -> None:
        packages = self.get(self.OPTIONS, token=self.edit_token).expect(200).data["packages"]
        self.assertIn(dict(id=self.product_id, name=self.product.name), packages)

        self.product.product_metadata = {}
        db_session.commit()

        self.create().expect(422, fields="product_id", what="bad_value")
        packages = self.get(self.OPTIONS, token=self.edit_token).expect(200).data["packages"]
        self.assertNotIn(self.product_id, [p["id"] for p in packages])
        self.assertEqual(0, self.count())

    def test_missing_and_bad_values_are_refused(self) -> None:
        yesterday = (local_today() - timedelta(days=1)).isoformat()
        for field, value in (
            ("product_id", ""),
            ("product_id", "GIFT-AB12-CD34"),
            ("valid_until", ""),
            ("valid_until", "2027-02-30"),
            ("valid_until", yesterday),
            ("giver_name", "å" * (MAX_NAME_LENGTH + 1)),
            ("receiver_name", {"name": "Björn"}),
            ("note", "å" * (MAX_CREATE_NOTE_LENGTH + 1)),
        ):
            with self.subTest(field=field, value=str(value)[:20]):
                response = self.create(**{field: value}).expect(422, fields=field)
                self.assertNotIn("AB12", response.response.text)
        for field in ("product_id", "valid_until"):
            with self.subTest(missing=field):
                self.create(**{field: None}).expect(400, fields=field, what="required")
        self.assertEqual(0, self.count())


class GiftCodeTakenCodeTest(GiftCodeTestData, SystestBase):
    """A new code that is already in the database, inside a transaction that has other work in it."""

    def setUp(self) -> None:
        super().setUp()
        self.product.product_metadata = {"gift_package": "access_3_months"}
        db_session.commit()

    def test_a_new_code_is_drawn_and_the_other_work_in_the_transaction_is_kept(self) -> None:
        # The API runs with this isolation level, and the tests with a lower one. The transaction has read the table
        # before the other code is stored, so it cannot see that code.
        db_session.rollback()
        db_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        self.assertEqual(0, db_session.query(GiftCode).filter_by(product_id=self.product_id).count())
        taken = f"GIFT{uuid4().hex[:8].upper()}"
        free = f"GIFT{uuid4().hex[:8].upper()}"

        def store_taken() -> None:
            try:
                self.add_code(code=taken)
            finally:
                db_session.remove()

        thread = Thread(target=store_taken)
        thread.start()
        thread.join(timeout=60)
        self.assertEqual(0, db_session.query(GiftCode).filter_by(product_id=self.product_id).count())

        product_name = f"Renamed {uuid4().hex}"
        db_session.get(Product, self.product_id).name = product_name
        db_session.flush()
        with patch("shop.gift_code_admin.random_code", side_effect=[taken, taken, free]) as drawn:
            created = create_gift_code(self.product_id, local_today())
        db_session.commit()

        self.assertEqual(3, drawn.call_count)
        self.assertEqual(free, self.stored(created["id"]).code)
        codes = db_session.query(GiftCode.code).filter_by(product_id=self.product_id).all()
        self.assertEqual({taken, free}, {code for (code,) in codes})
        self.assertEqual(product_name, db_session.get(Product, self.product_id).name)
