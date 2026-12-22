from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from logging import DEBUG
from typing import Any, Optional
from unittest.mock import patch

import membership.models
import shop.models
from core.service_users import SERVICE_USERS, TEST_SERVICE_USER_ID
from flask import g
from membership.models import Member
from service.api_definition import Arg
from service.db import db_session
from service.error import (
    GENERIC_500_ERROR_MESSAGE,
    BadRequest,
    Forbidden,
    InternalServerError,
    NotFound,
    UnprocessableEntity,
    error_handler_api,
)
from service.logging import logger
from shop.gift_code_admin import (
    CODE_CHARACTERS,
    GIFT_CODE_CANCELLED,
    GIFT_CODE_EXPIRED,
    GIFT_CODE_REDEEMED,
    MAX_CANCEL_NOTE_LENGTH,
    MAX_CODE_ATTEMPTS,
    MAX_CREATE_NOTE_LENGTH,
    MAX_NAME_LENGTH,
    admin_users_only,
    cancel_gift_code,
    create_gift_code,
    create_options,
    gift_code_entity,
    iso_day,
    latest_valid_until,
    local_midnight_as_utc,
    members_over_lab_access_limit,
    never_in_the_address,
    one_year_before,
    random_code,
    text_only,
    unused_on_date,
)
from shop.models import GiftCode, ProductAction, Transaction, TransactionAction, TransactionContent
from sqlalchemy.exc import DataError, OperationalError
from test_aid.test_base import FlaskTestBase

TODAY = date(2027, 1, 20)


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def frozen_today(day: date = TODAY) -> Any:
    return patch("shop.gift_code_admin.local_today", return_value=day)


class GiftCodeAdminTestBase(FlaskTestBase):
    models = [membership.models, shop.models]

    def setUp(self) -> None:
        super().setUp()
        # The in-memory database lives as long as the class, so every test starts from no codes and no actions.
        db_session.query(GiftCode).delete()
        db_session.query(ProductAction).delete()
        db_session.query(TransactionAction).delete()
        db_session.query(TransactionContent).delete()
        db_session.query(Transaction).delete()
        db_session.commit()
        self.category = self.db.create_category()
        self.product = self.db.create_product(category_id=self.category.id, name="Package 3 months")
        db_session.commit()
        self.counter = 0

    def tearDown(self) -> None:
        db_session.rollback()
        super().tearDown()

    def add_code(self, code: Optional[str] = None, **kwargs: Any) -> GiftCode:
        self.counter += 1
        values: dict[str, Any] = dict(
            code=code or f"GIFT-ADM-{self.counter:04d}",
            product_id=self.product.id,
            source=GiftCode.Source.admin,
            valid_until=date(2027, 2, 28),
            price_paid=Decimal("0"),
        )
        values.update(kwargs)
        gift_code = GiftCode(**values)
        db_session.add(gift_code)
        db_session.commit()
        return gift_code

    def add_action(self, days: int, product_id: Optional[int] = None, **kwargs: Any) -> ProductAction:
        values: dict[str, Any] = dict(
            product_id=product_id or self.product.id, action_type=ProductAction.ADD_LABACCESS_DAYS, value=days
        )
        values.update(kwargs)
        action = ProductAction(**values)
        db_session.add(action)
        db_session.commit()
        return action


class GiftCodeListTest(GiftCodeAdminTestBase):
    def list_codes(self, **kwargs: Any) -> dict[str, Any]:
        args: dict[str, Any] = dict(sort_by=None, sort_order=None, search=None, status=None, page_size=None, page=None)
        args.update(kwargs)
        return gift_code_entity.list(**args)

    def codes(self, **kwargs: Any) -> list[str]:
        return [row["code"] for row in self.list_codes(**kwargs)["data"]]

    def test_list_is_newest_first_and_ties_go_to_the_highest_id(self) -> None:
        old = self.add_code("GIFT-OLD", created_at=datetime(2026, 12, 1, 10, 0, 0))
        first = self.add_code("GIFT-SAME-1", created_at=datetime(2026, 12, 20, 10, 0, 0))
        second = self.add_code("GIFT-SAME-2", created_at=datetime(2026, 12, 20, 10, 0, 0))
        newest = self.add_code("GIFT-NEW", created_at=datetime(2026, 12, 30, 10, 0, 0))

        self.assertEqual(["GIFTNEW", "GIFTSAME2", "GIFTSAME1", "GIFTOLD"], self.codes())
        self.assertEqual([newest.id, second.id, first.id, old.id], [r["id"] for r in self.list_codes()["data"]])

    def test_list_shows_package_buyer_giver_receiver_and_who_redeemed_it(self) -> None:
        member = self.db.create_member(firstname="Rik", lastname="Receiver")
        self.add_code(
            "GIFT-FULL",
            status=GiftCode.Status.redeemed,
            price_paid=Decimal("1499.50"),
            buyer_name="Bea Buyer",
            buyer_email="bea@example.com",
            giver_name="Bea",
            receiver_name="Rik",
            redeemed_by_member_id=member.member_id,
            redeemed_at=datetime(2027, 1, 5, 12, 30),
        )

        [row] = self.list_codes()["data"]

        self.assertEqual("GIFTFULL", row["code"])
        self.assertEqual("Package 3 months", row["product_name"])
        self.assertEqual("redeemed", row["status"])
        self.assertEqual("2027-02-28", row["valid_until"])
        self.assertEqual("1499.50", str(Decimal(str(row["price_paid"])).quantize(Decimal("0.01"))))
        self.assertEqual("Bea Buyer", row["buyer_name"])
        self.assertEqual("bea@example.com", row["buyer_email"])
        self.assertEqual("Bea", row["giver_name"])
        self.assertEqual("Rik", row["receiver_name"])
        self.assertEqual(member.member_id, row["redeemed_by_member_id"])
        self.assertEqual(member.member_number, row["redeemed_by_member_number"])
        self.assertEqual("Rik", row["redeemed_by_firstname"])
        self.assertEqual("Receiver", row["redeemed_by_lastname"])
        self.assertEqual("2027-01-05T12:30:00+00:00", row["redeemed_at"])
        self.assertIsNone(row["cancelled_by_firstname"])

    def test_list_marks_active_codes_past_valid_until_as_expired(self) -> None:
        self.add_code("GIFT-LAST-DAY", valid_until=TODAY)
        self.add_code("GIFT-PAST", valid_until=TODAY - timedelta(days=1))
        self.add_code("GIFT-REDEEMED-PAST", valid_until=TODAY - timedelta(days=1), status=GiftCode.Status.redeemed)

        with frozen_today():
            rows = {row["code"]: row["expired"] for row in self.list_codes()["data"]}

        self.assertEqual({"GIFTLASTDAY": False, "GIFTPAST": True, "GIFTREDEEMEDPAST": False}, rows)

    def test_search_by_code_with_or_without_hyphens_in_any_case(self) -> None:
        self.add_code("GIFT-AB12-CD34")
        self.add_code("GIFT-ZZ99-YY88")

        for typed in ("GIFT-AB12-CD34", "gift-ab12-cd34", "giftab12cd34", "Ab12", "ab12-cd", "-cd34", "ab-12"):
            with self.subTest(typed=typed):
                self.assertEqual(["GIFTAB12CD34"], self.codes(search=typed))

    def test_search_by_code_typed_with_spaces(self) -> None:
        self.add_code("GIFT-AB12-CD34")
        self.add_code("GIFT-AB12-ZZ99")

        self.assertEqual(["GIFTAB12CD34"], self.codes(search="gift ab12 cd34"))

    def test_search_by_buyer_giver_and_receiver_name_and_buyer_email(self) -> None:
        self.add_code("GIFT-ONE", buyer_name="Bea Buyer", buyer_email="bea.buyer@example.com")
        self.add_code("GIFT-TWO", giver_name="Gunnar Giver")
        self.add_code("GIFT-THREE", receiver_name="Rakel Receiver")
        self.add_code("GIFT-FOUR", buyer_name="Someone Else")

        self.assertEqual(["GIFTONE"], self.codes(search="Bea"))
        self.assertEqual(["GIFTONE"], self.codes(search="buyer@example"))
        self.assertEqual(["GIFTTWO"], self.codes(search="Gunnar"))
        self.assertEqual(["GIFTTHREE"], self.codes(search="Rakel"))

    def test_search_with_several_words_needs_all_of_them(self) -> None:
        self.add_code("GIFT-ONE", buyer_name="Bea Buyer", receiver_name="Rik")
        self.add_code("GIFT-TWO", buyer_name="Bea Other", receiver_name="Sam")

        self.assertEqual(["GIFTONE"], self.codes(search="Bea Rik"))
        self.assertEqual(["GIFTTWO", "GIFTONE"], self.codes(search="Bea"))
        self.assertEqual([], self.codes(search="Bea Nobody"))

    def test_search_with_non_ascii_name(self) -> None:
        self.add_code("GIFT-ONE", receiver_name="Åsa Öberg")
        self.add_code("GIFT-TWO", receiver_name="Asa Oberg")

        self.assertEqual(["GIFTONE"], self.codes(search="Åsa"))
        self.assertEqual(["GIFTONE"], self.codes(search="Öberg"))

    def test_search_does_not_treat_percent_and_underscore_as_wildcards(self) -> None:
        self.add_code("GIFT-ONE", buyer_name="Bea Buyer", buyer_email="bea_buyer@example.com")
        self.add_code("GIFT-TWO", buyer_name="Bob", buyer_email="beaXbuyer@example.com")

        self.assertEqual([], self.codes(search="%"))
        self.assertEqual(["GIFTONE"], self.codes(search="bea_buyer"))

    def test_empty_search_lists_everything(self) -> None:
        self.add_code("GIFT-ONE")
        self.add_code("GIFT-TWO")

        for typed in (None, "", "   "):
            with self.subTest(typed=typed):
                self.assertEqual(2, self.list_codes(search=typed)["total"])

    def test_search_that_matches_nothing(self) -> None:
        self.add_code("GIFT-ONE")

        result = self.list_codes(search="nothing like this")

        self.assertEqual((0, []), (result["total"], result["data"]))

    def test_filter_by_status(self) -> None:
        self.add_code("GIFT-ACTIVE")
        self.add_code("GIFT-REDEEMED", status=GiftCode.Status.redeemed)
        self.add_code("GIFT-CANCELLED", status=GiftCode.Status.cancelled)

        self.assertEqual(["GIFTACTIVE"], self.codes(status="active"))
        self.assertEqual(["GIFTREDEEMED"], self.codes(status="redeemed"))
        self.assertEqual(["GIFTCANCELLED"], self.codes(status="cancelled"))
        self.assertEqual(3, self.list_codes()["total"])

    def test_status_filter_and_search_combine(self) -> None:
        self.add_code("GIFT-A1", buyer_name="Bea")
        self.add_code("GIFT-A2", buyer_name="Bea", status=GiftCode.Status.cancelled)
        self.add_code("GIFT-A3", buyer_name="Other")

        self.assertEqual(["GIFTA1"], self.codes(search="Bea", status="active"))

    def test_list_is_paged(self) -> None:
        for i in range(5):
            self.add_code(f"GIFT-PAGE-{i}", created_at=datetime(2026, 12, 1 + i))

        result = self.list_codes(page_size=2, page=3)

        self.assertEqual((5, 3, 2, 3), (result["total"], result["page"], result["page_size"], result["last_page"]))
        self.assertEqual(["GIFTPAGE0"], [r["code"] for r in result["data"]])

    def test_list_can_be_sorted_on_another_column_and_rejects_unknown_columns(self) -> None:
        self.add_code("GIFT-B", valid_until=date(2027, 3, 1))
        self.add_code("GIFT-A", valid_until=date(2027, 2, 1))

        self.assertEqual(["GIFTA", "GIFTB"], self.codes(sort_by="valid_until", sort_order="asc"))
        with self.assertRaises(UnprocessableEntity):
            self.list_codes(sort_by="product_name")

    def test_an_unknown_sort_column_is_not_repeated_in_the_error(self) -> None:
        for sort_by in ("GIFT-AB12-CD34", "GIFTAB12CD34", "ågift"):
            with self.subTest(sort_by=sort_by):
                with self.assertRaises(UnprocessableEntity) as cm:
                    self.list_codes(sort_by=sort_by)
                self.assertNotIn(sort_by, str(cm.exception.message))
                self.assertNotIn(sort_by, repr(cm.exception))

    def test_read_one_code_with_names_of_who_redeemed_and_who_cancelled_it(self) -> None:
        canceller = self.db.create_member(firstname="Ada", lastname="Admin")
        gift_code = self.add_code(
            "GIFT-READ",
            status=GiftCode.Status.cancelled,
            cancelled_by_member_id=canceller.member_id,
            cancelled_at=datetime(2027, 1, 6, 9, 0),
            note="Refunded",
        )

        row = gift_code_entity.read(gift_code.id)

        self.assertEqual("GIFTREAD", row["code"])
        self.assertEqual("Package 3 months", row["product_name"])
        self.assertEqual("Ada", row["cancelled_by_firstname"])
        self.assertEqual("Admin", row["cancelled_by_lastname"])
        self.assertEqual("Refunded", row["note"])
        with self.assertRaises(NotFound):
            gift_code_entity.read(gift_code.id + 1000)


class GiftCodeSearchErrorTest(GiftCodeAdminTestBase):
    """What happens to the search terms when the search fails or its arguments are wrong."""

    CODE = "GIFT-AB12-CD34"

    def search_fails(self, error: Exception) -> tuple[Exception, str]:
        """Run a search for the code while the database fails, and return what was raised and everything logged."""
        with patch("sqlalchemy.orm.Query.count", side_effect=error):
            with self.assertLogs(logger, DEBUG) as logs:
                with self.app.test_request_context():
                    with self.assertRaises(InternalServerError) as cm:
                        gift_code_entity.list(
                            sort_by=None, sort_order=None, search=self.CODE, status=None, page_size=None, page=None
                        )
                    # What the API does with the error it was given: it is logged only when the error asks for it.
                    error_handler_api(cm.exception)
        return cm.exception, "\n".join(logs.output)

    def test_a_database_error_during_a_search_does_not_log_or_return_the_search_terms(self) -> None:
        statement = "SELECT gift_code.id FROM gift_code WHERE gift_code.code LIKE %(code_1)s"
        params = {"code_1": "%GIFTAB12CD34%", "name": "%GIFT-AB12-CD34%"}
        errors = (
            OperationalError(statement, params, Exception(2013, "Lost connection to MySQL server")),
            DataError(statement, params, Exception(1366, "Incorrect string value")),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                # The error as SQLAlchemy writes it does carry the terms, which is what the test guards against.
                self.assertIn("AB12", str(error))

                raised, logged = self.search_fails(error)

                self.assertIn(type(error).__name__, logged)
                for text in (logged, str(raised), repr(raised), str(raised.message)):
                    self.assertNotIn("AB12", text)
                    self.assertNotIn("GIFT", text)
                self.assertEqual(GENERIC_500_ERROR_MESSAGE, raised.message)
                self.assertEqual(500, raised.code)
                self.assertIsNone(raised.__cause__)

    def test_a_database_error_while_reading_a_page_is_handled_the_same_way(self) -> None:
        self.add_code(self.CODE)
        error = OperationalError("SELECT ... LIKE %(code_1)s", {"code_1": "%GIFTAB12CD34%"}, Exception(2013, "Lost"))

        with patch("sqlalchemy.orm.Query.all", side_effect=error):
            with self.assertRaises(InternalServerError) as cm:
                gift_code_entity.list(
                    sort_by=None, sort_order=None, search=self.CODE, status=None, page_size=None, page=None
                )

        self.assertNotIn("AB12", repr(cm.exception))

    def fill(self, arguments: Any, **sent: Any) -> dict[str, Any]:
        """What the route is given for the arguments of a request, or the error the request is answered with."""
        kwargs: dict[str, Any] = {}
        with self.app.test_request_context(json=sent):
            Arg.fill_args(Arg.get_args(arguments), kwargs)
        return kwargs

    def test_a_bad_value_for_status_order_or_paging_is_refused_without_repeating_it(self) -> None:
        sent = ("GIFT-AB12-CD34", "GIFTAB12CD34", "ågift-ab12", "x" * 300)
        for name in ("status", "sort_order", "page", "page_size"):
            for value in sent + (-1, "1.5", {"code": "GIFT-AB12-CD34"}, ["GIFT-AB12-CD34"]):
                with self.subTest(name=name, value=str(value)[:20]):
                    with self.assertRaises(UnprocessableEntity) as cm:
                        self.fill(gift_code_entity.list, **{name: value})
                    for text in (str(cm.exception.message), repr(cm.exception)):
                        self.assertNotIn("AB12", text)
                        self.assertNotIn("ågift", text)
                        self.assertNotIn("xxxx", text)
                    self.assertEqual(name, cm.exception.fields)
                    self.assertEqual("bad_value", cm.exception.what)

    def test_the_allowed_values_for_status_order_and_paging_are_still_accepted(self) -> None:
        for status in ("active", "redeemed", "cancelled"):
            self.assertEqual(status, self.fill(gift_code_entity.list, status=status)["status"])
        for order in ("asc", "desc"):
            self.assertEqual(order, self.fill(gift_code_entity.list, sort_order=order)["sort_order"])
        arguments = self.fill(gift_code_entity.list, page="2", page_size=0)
        self.assertEqual((2, 0), (arguments["page"], arguments["page_size"]))
        with self.assertRaises(UnprocessableEntity):
            self.fill(gift_code_entity.list, page=0)
        with self.assertRaises(UnprocessableEntity):
            self.fill(gift_code_entity.list, page_size=-1)

    def test_a_bad_report_date_is_refused_without_repeating_it(self) -> None:
        def report(date: Any = Arg(iso_day)) -> Any:
            return date

        for value in ("GIFT-AB12-CD34", "31/12/2026", "", "2026-13-01", 20261231, {"code": "GIFT-AB12-CD34"}):
            with self.subTest(value=str(value)):
                with self.assertRaises(UnprocessableEntity) as cm:
                    self.fill(report, date=value)
                self.assertNotIn("AB12", str(cm.exception.message))
                self.assertNotIn("31/12", str(cm.exception.message))
                self.assertNotIn("2026", str(cm.exception.message))
        self.assertEqual(date(2026, 12, 31), self.fill(report, date="2026-12-31")["date"])


class GiftCodeCancelTest(GiftCodeAdminTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.admin = self.db.create_member(firstname="Ada", lastname="Admin")

    def cancel(self, gift_code_id: int, note: str, member_id: Optional[int]) -> dict[str, Any]:
        """Cancel the way the route does, which commits when the view returns."""
        result = cancel_gift_code(gift_code_id, note, member_id)
        db_session.commit()
        return result

    def stored(self, gift_code: GiftCode) -> GiftCode:
        db_session.expire_all()
        return db_session.get(GiftCode, gift_code.id)

    def assert_refused(self, gift_code: GiftCode, what: str, note: str = "A reason") -> UnprocessableEntity:
        before = self.stored(gift_code)
        snapshot = (before.status, before.note, before.cancelled_by_member_id, before.cancelled_at)

        with self.assertRaises(UnprocessableEntity) as cm:
            self.cancel(gift_code.id, note, self.admin.member_id)
        db_session.rollback()

        self.assertEqual(what, cm.exception.what)
        after = self.stored(gift_code)
        self.assertEqual(snapshot, (after.status, after.note, after.cancelled_by_member_id, after.cancelled_at))
        # The code grants access, so the refusal must not repeat it.
        self.assertNotIn(gift_code.code, str(cm.exception.message))
        self.assertNotIn(gift_code.code, repr(cm.exception))
        return cm.exception

    def test_cancel_an_active_code_stores_status_who_when_and_the_note(self) -> None:
        gift_code = self.add_code("GIFT-CANCEL-1")
        before = utc_now()

        with frozen_today():
            result = self.cancel(gift_code.id, "Refunded in Stripe", self.admin.member_id)

        stored = self.stored(gift_code)
        self.assertEqual(GiftCode.Status.cancelled, stored.status)
        self.assertEqual(self.admin.member_id, stored.cancelled_by_member_id)
        self.assertLessEqual(before - timedelta(seconds=1), stored.cancelled_at)
        self.assertLessEqual(stored.cancelled_at, utc_now() + timedelta(seconds=1))
        self.assertEqual("Refunded in Stripe", stored.note)
        self.assertEqual("cancelled", result["status"])
        self.assertEqual("Ada", result["cancelled_by_firstname"])
        self.assertEqual("Refunded in Stripe", result["note"])
        self.assertIsNone(stored.redeemed_by_member_id)

    def test_cancelled_at_has_no_fraction_of_a_second_so_it_is_never_rounded_up_a_second(self) -> None:
        class JustBeforeMidnight(datetime):
            """23:59:59.6 in Stockholm on 31 December, which MySQL would store as 00:00:00 on 1 January."""

            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return datetime(2026, 12, 31, 22, 59, 59, 600000, tzinfo=tz)

        gift_code = self.add_code("GIFT-CANCEL-MS")

        with frozen_today(), patch("shop.gift_code_admin.datetime", JustBeforeMidnight):
            self.cancel(gift_code.id, "Refunded", self.admin.member_id)

        self.assertEqual(datetime(2026, 12, 31, 22, 59, 59), self.stored(gift_code).cancelled_at)

    def test_note_is_trimmed_and_may_be_non_ascii(self) -> None:
        gift_code = self.add_code("GIFT-CANCEL-2")

        with frozen_today():
            self.cancel(gift_code.id, "  Återbetald via Stripe 🎁\n", self.admin.member_id)

        self.assertEqual("Återbetald via Stripe 🎁", self.stored(gift_code).note)

    def test_a_note_written_when_the_code_was_created_is_kept(self) -> None:
        gift_code = self.add_code("GIFT-CANCEL-3", note="Gift for Rik")

        with frozen_today():
            self.cancel(gift_code.id, "Refunded", self.admin.member_id)

        self.assertEqual("Gift for Rik\n\nRefunded", self.stored(gift_code).note)

    def test_a_service_user_cancels_without_a_member(self) -> None:
        gift_code = self.add_code("GIFT-CANCEL-4")

        with frozen_today():
            self.cancel(gift_code.id, "Refunded", None)

        stored = self.stored(gift_code)
        self.assertEqual(GiftCode.Status.cancelled, stored.status)
        self.assertIsNone(stored.cancelled_by_member_id)

    def test_cancel_on_the_last_valid_day_but_not_the_day_after(self) -> None:
        last_day = self.add_code("GIFT-LAST-DAY", valid_until=TODAY)
        past = self.add_code("GIFT-PAST-DAY", valid_until=TODAY - timedelta(days=1))

        with frozen_today():
            self.cancel(last_day.id, "Refunded", self.admin.member_id)
            self.assert_refused(past, GIFT_CODE_EXPIRED)

        self.assertEqual(GiftCode.Status.cancelled, self.stored(last_day).status)
        self.assertEqual(GiftCode.Status.active, self.stored(past).status)

    def test_a_redeemed_code_cannot_be_cancelled(self) -> None:
        member = self.db.create_member()
        gift_code = self.add_code(
            "GIFT-REDEEMED-1",
            status=GiftCode.Status.redeemed,
            redeemed_by_member_id=member.member_id,
            redeemed_at=datetime(2027, 1, 10),
        )

        with frozen_today():
            error = self.assert_refused(gift_code, GIFT_CODE_REDEEMED)

        self.assertEqual("This gift code has been redeemed and cannot be cancelled.", error.message)

    def test_an_already_cancelled_code_cannot_be_cancelled_again_and_keeps_the_first_cancel(self) -> None:
        first = self.db.create_member(firstname="First")
        gift_code = self.add_code(
            "GIFT-CANCELLED-1",
            status=GiftCode.Status.cancelled,
            cancelled_by_member_id=first.member_id,
            cancelled_at=datetime(2027, 1, 10),
            note="First reason",
        )

        with frozen_today():
            error = self.assert_refused(gift_code, GIFT_CODE_CANCELLED)

        self.assertEqual("This gift code is already cancelled.", error.message)
        self.assertEqual("First reason", self.stored(gift_code).note)

    def test_a_redeemed_code_past_valid_until_is_refused_as_redeemed(self) -> None:
        gift_code = self.add_code(
            "GIFT-REDEEMED-2", status=GiftCode.Status.redeemed, valid_until=TODAY - timedelta(days=30)
        )

        with frozen_today():
            self.assert_refused(gift_code, GIFT_CODE_REDEEMED)

    def test_an_expired_code_is_refused_with_its_own_message(self) -> None:
        gift_code = self.add_code("GIFT-EXPIRED-1", valid_until=TODAY - timedelta(days=1))

        with frozen_today():
            error = self.assert_refused(gift_code, GIFT_CODE_EXPIRED)

        self.assertEqual("This gift code has expired and cannot be cancelled.", error.message)

    def test_a_note_is_required(self) -> None:
        gift_code = self.add_code("GIFT-NOTE-1")

        with frozen_today():
            for note in ("", " ", "\n\t "):
                with self.subTest(note=note):
                    self.assert_refused(gift_code, "required", note=note)

    def test_the_longest_allowed_note_is_accepted_and_one_more_character_is_not(self) -> None:
        accepted = self.add_code("GIFT-NOTE-2")
        refused = self.add_code("GIFT-NOTE-3")
        longest = "å" * (MAX_CANCEL_NOTE_LENGTH - 1) + "🎁"

        with frozen_today():
            self.cancel(accepted.id, longest, self.admin.member_id)
            self.assert_refused(refused, "bad_value", note=longest + "x")

        self.assertEqual(longest, self.stored(accepted).note)

    def test_an_unknown_code_is_not_found(self) -> None:
        with frozen_today():
            with self.assertRaises(NotFound):
                self.cancel(999999, "Refunded", self.admin.member_id)


class RouteGuardTest(GiftCodeAdminTestBase):
    def call(self, guard: Any, user_id: Optional[int] = 17, query: str = "") -> str:
        with self.app.test_request_context(f"/gift_code{query}"):
            g.user_id = user_id
            return guard(lambda: "reached")()

    def test_a_member_and_the_test_service_user_are_let_through(self) -> None:
        for user_id in (1, 17, TEST_SERVICE_USER_ID):
            with self.subTest(user_id=user_id):
                self.assertEqual("reached", self.call(admin_users_only, user_id))

    def test_every_other_service_account_is_refused(self) -> None:
        others = [u for u in SERVICE_USERS if u.id != TEST_SERVICE_USER_ID]
        self.assertTrue(others)
        for user_id in [u.id for u in others] + [-99, None]:
            with self.subTest(user_id=user_id):
                with self.assertRaises(Forbidden):
                    self.call(admin_users_only, user_id)

    def test_a_request_with_a_query_string_is_refused_without_repeating_it(self) -> None:
        self.assertEqual("reached", self.call(never_in_the_address))
        with self.assertRaises(BadRequest) as cm:
            self.call(never_in_the_address, query="?search=GIFT-AB12-CD34")
        self.assertNotIn("AB12", str(cm.exception.message))
        self.assertNotIn("AB12", repr(cm.exception))

    def test_text_only_accepts_a_string_and_nothing_else(self) -> None:
        for value in ("", "Återbetald 🎁", "x" * 5000):
            with self.subTest(value=value[:10]):
                self.assertEqual(value, text_only(value))
        for value in ({}, [], ["a"], 0, 12, 1.5, True, False):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    text_only(value)


class UnusedOnDateTest(GiftCodeAdminTestBase):
    DAY = date(2026, 12, 31)

    def codes(self, report: dict[str, Any], group: str) -> list[str]:
        return [row["code"] for row in report[group]["codes"]]

    def test_codes_are_split_into_still_valid_and_expired_on_the_date(self) -> None:
        self.add_code("GIFT-VALID-LAST-DAY", valid_until=self.DAY, created_at=datetime(2026, 11, 1))
        self.add_code("GIFT-VALID-LATER", valid_until=date(2027, 2, 28), created_at=datetime(2026, 11, 1))
        self.add_code(
            "GIFT-EXPIRED-DAY-BEFORE", valid_until=self.DAY - timedelta(days=1), created_at=datetime(2026, 5, 1)
        )

        report = unused_on_date(self.DAY)

        self.assertEqual("2026-12-31", report["date"])
        self.assertEqual(["GIFTVALIDLASTDAY", "GIFTVALIDLATER"], self.codes(report, "valid"))
        self.assertEqual(["GIFTEXPIREDDAYBEFORE"], self.codes(report, "expired"))

    def test_each_group_has_a_count_and_the_total_price_paid(self) -> None:
        created = datetime(2026, 11, 1)
        self.add_code("GIFT-V1", price_paid=Decimal("0.10"), created_at=created)
        self.add_code("GIFT-V2", price_paid=Decimal("0.20"), created_at=created)
        self.add_code("GIFT-V3", price_paid=Decimal("1750.00"), created_at=created)
        self.add_code("GIFT-E1", price_paid=Decimal("400"), valid_until=date(2026, 6, 30), created_at=created)
        self.add_code("GIFT-FREE", price_paid=Decimal("0"), valid_until=date(2026, 6, 30), created_at=created)

        report = unused_on_date(self.DAY)

        self.assertEqual((3, "1750.30"), (report["valid"]["count"], report["valid"]["total_price_paid"]))
        self.assertEqual((2, "400.00"), (report["expired"]["count"], report["expired"]["total_price_paid"]))

    def test_a_date_with_no_unused_codes_gives_two_empty_groups(self) -> None:
        report = unused_on_date(self.DAY)

        for group in ("valid", "expired"):
            self.assertEqual({"count": 0, "total_price_paid": "0.00", "codes": []}, report[group])

    def test_codes_created_after_the_date_are_not_counted(self) -> None:
        self.add_code("GIFT-LATER", created_at=datetime(2027, 1, 2, 10, 0))

        report = unused_on_date(self.DAY)

        self.assertEqual(0, report["valid"]["count"] + report["expired"]["count"])

    def test_the_date_is_a_day_in_stockholm_time(self) -> None:
        # In December Stockholm is one hour ahead of UTC, so 22:59 UTC is 23:59 on the 31st and 23:00 UTC is 1 January.
        self.add_code("GIFT-LAST-MINUTE", created_at=datetime(2026, 12, 31, 22, 59, 59))
        self.add_code("GIFT-NEXT-DAY", created_at=datetime(2026, 12, 31, 23, 0, 0))

        report = unused_on_date(self.DAY)

        self.assertEqual(["GIFTLASTMINUTE"], self.codes(report, "valid"))
        self.assertEqual(datetime(2026, 12, 31, 23, 0, 0), local_midnight_as_utc(date(2027, 1, 1)))
        self.assertEqual(datetime(2027, 6, 30, 22, 0, 0), local_midnight_as_utc(date(2027, 7, 1)))

    def test_a_code_redeemed_or_cancelled_before_the_end_of_the_date_is_not_counted_but_one_after_is(self) -> None:
        member = self.db.create_member()
        created = datetime(2026, 11, 1)
        redeemed = dict(status=GiftCode.Status.redeemed, redeemed_by_member_id=member.member_id)
        self.add_code("GIFT-REDEEMED-BEFORE", created_at=created, redeemed_at=datetime(2026, 12, 15), **redeemed)
        self.add_code(
            "GIFT-REDEEMED-LAST-MINUTE", created_at=created, redeemed_at=datetime(2026, 12, 31, 22, 59), **redeemed
        )
        self.add_code("GIFT-REDEEMED-AFTER", created_at=created, redeemed_at=datetime(2027, 1, 3), **redeemed)
        self.add_code(
            "GIFT-CANCELLED-BEFORE",
            created_at=created,
            status=GiftCode.Status.cancelled,
            cancelled_at=datetime(2026, 12, 15),
        )
        self.add_code(
            "GIFT-CANCELLED-AFTER",
            created_at=created,
            status=GiftCode.Status.cancelled,
            cancelled_at=datetime(2027, 1, 3),
        )

        report = unused_on_date(self.DAY)

        self.assertEqual(["GIFTCANCELLEDAFTER", "GIFTREDEEMEDAFTER"], sorted(self.codes(report, "valid")))
        self.assertEqual([], self.codes(report, "expired"))

    def test_a_code_marked_redeemed_or_cancelled_without_a_time_is_not_counted(self) -> None:
        created = datetime(2026, 11, 1)
        self.add_code("GIFT-REDEEMED-NO-TIME", created_at=created, status=GiftCode.Status.redeemed)
        self.add_code("GIFT-CANCELLED-NO-TIME", created_at=created, status=GiftCode.Status.cancelled)

        report = unused_on_date(self.DAY)

        self.assertEqual(0, report["valid"]["count"] + report["expired"]["count"])

    def test_the_codes_in_the_report_do_not_carry_the_note(self) -> None:
        self.add_code("GIFT-NOTE", created_at=datetime(2026, 12, 1, 10, 0, 0), note="Refund to anna@example.com")

        report = unused_on_date(date(2026, 12, 31))

        for group in ("valid", "expired"):
            for code in report[group]["codes"]:
                self.assertNotIn("note", code)
        self.assertEqual(1, report["valid"]["count"] + report["expired"]["count"])
        self.assertNotIn("anna@example.com", str(report))

    def test_the_codes_in_the_report_have_the_package_buyer_and_valid_until(self) -> None:
        self.add_code(
            "GIFT-DETAIL",
            created_at=datetime(2026, 11, 1),
            price_paid=Decimal("700"),
            buyer_name="Bea Buyer",
            valid_until=date(2027, 2, 28),
        )

        [row] = unused_on_date(self.DAY)["valid"]["codes"]

        self.assertEqual("GIFTDETAIL", row["code"])
        self.assertEqual("Package 3 months", row["product_name"])
        self.assertEqual("Bea Buyer", row["buyer_name"])
        self.assertEqual("2027-02-28", row["valid_until"])


class LabAccessOverLimitTest(GiftCodeAdminTestBase):
    NOW = datetime(2027, 1, 20, 12, 0)

    def order(self, member: Member, *days: int, **kwargs: Any) -> Transaction:
        """An order for the package with one lab access action for each of `days`, as redeeming a code makes."""
        transaction = self.db.create_transaction(member_id=member.member_id, amount=Decimal("0.00"))
        content = self.db.create_transaction_content(
            transaction_id=transaction.id, product_id=self.product.id, amount=Decimal("0.00")
        )
        for value in days:
            values: dict[str, Any] = dict(
                content_id=content.id,
                action_type=ProductAction.ADD_LABACCESS_DAYS,
                value=value,
                status=TransactionAction.Status.completed,
            )
            values.update(kwargs)
            db_session.add(TransactionAction(**values))
        db_session.commit()
        return transaction

    def redeem(self, member: Member, code: str, *days: int, **kwargs: Any) -> GiftCode:
        """Redeem a code whose order gave `days` of lab access, which the package may no longer give."""
        values: dict[str, Any] = dict(
            status=GiftCode.Status.redeemed,
            redeemed_by_member_id=member.member_id,
            redeemed_at=datetime(2026, 12, 1, 12, 0),
        )
        if "redeemed_transaction_id" not in kwargs:
            values["redeemed_transaction_id"] = self.order(member, *days).id
        values.update(kwargs)
        return self.add_code(code, **values)

    def report(self) -> dict[str, Any]:
        with frozen_today():
            return members_over_lab_access_limit(now=self.NOW)

    def members(self) -> dict[int, int]:
        return {m["member_number"]: m["lab_access_days"] for m in self.report()["members"]}

    def test_a_member_with_more_than_365_days_in_total_is_listed_with_the_total(self) -> None:
        member = self.db.create_member(firstname="Lars", lastname="Limit")
        self.redeem(member, "GIFT-LIM-1", 183)
        self.redeem(member, "GIFT-LIM-2", 183)

        report = self.report()

        self.assertEqual("2026-01-20", report["since"])
        self.assertEqual(365, report["limit_days"])
        self.assertEqual(
            [
                dict(
                    member_id=member.member_id,
                    member_number=member.member_number,
                    firstname="Lars",
                    lastname="Limit",
                    lab_access_days=366,
                    gift_code_count=2,
                )
            ],
            report["members"],
        )

    def test_exactly_365_days_is_not_listed_and_366_is_listed(self) -> None:
        at_limit = self.db.create_member()
        over_limit = self.db.create_member()
        self.redeem(at_limit, "GIFT-AT-1", 365)
        self.redeem(over_limit, "GIFT-OVER-1", 366)

        self.assertEqual({over_limit.member_number: 366}, self.members())

    def test_the_days_are_the_ones_the_order_gave_not_the_ones_the_package_gives_now(self) -> None:
        reduced = self.db.create_member()
        increased = self.db.create_member()
        # The package now gives 180 + 400 days, whatever it gave when the codes were redeemed.
        self.add_action(180)
        self.add_action(400)
        # Two orders gave 200 days each, which is 400 days granted and more than the limit.
        self.redeem(reduced, "GIFT-THEN-1", 200)
        self.redeem(reduced, "GIFT-THEN-2", 200)
        # Two orders gave 100 days each, which is under the limit although the package gives more now.
        self.redeem(increased, "GIFT-THEN-3", 100)
        self.redeem(increased, "GIFT-THEN-4", 100)

        self.assertEqual({reduced.member_number: 400}, self.members())

    def test_an_order_with_several_lab_access_actions_counts_all_of_them(self) -> None:
        member = self.db.create_member()
        self.redeem(member, "GIFT-MULTI-1", 200, 200)

        self.assertEqual({member.member_number: 400}, self.members())

    def test_a_code_without_an_order_is_not_counted(self) -> None:
        member = self.db.create_member()
        self.redeem(member, "GIFT-NOORDER-1", 400, redeemed_transaction_id=None)
        self.redeem(member, "GIFT-NOORDER-2", 300)

        self.assertEqual({}, self.members())

    def test_members_are_listed_with_the_most_days_first(self) -> None:
        less = self.db.create_member()
        more = self.db.create_member()
        self.redeem(less, "GIFT-ORDER-1", 400)
        self.redeem(more, "GIFT-ORDER-2", 500)

        self.assertEqual([more.member_id, less.member_id], [m["member_id"] for m in self.report()["members"]])

    def test_only_codes_redeemed_in_the_last_12_months_count(self) -> None:
        member = self.db.create_member()
        self.redeem(member, "GIFT-WIN-1", 200, redeemed_at=datetime(2026, 1, 19, 22, 59))
        self.redeem(member, "GIFT-WIN-2", 200, redeemed_at=datetime(2026, 6, 1))

        self.assertEqual({}, self.members())

        # 2026-01-19 23:00 UTC is the start of 20 January in Stockholm: the window includes the whole day.
        self.redeem(member, "GIFT-WIN-3", 200, redeemed_at=datetime(2026, 1, 19, 23, 0))

        self.assertEqual({member.member_number: 400}, self.members())

    def test_a_redemption_after_now_is_not_counted_but_one_at_now_is(self) -> None:
        member = self.db.create_member()
        self.redeem(member, "GIFT-FUT-1", 200, redeemed_at=self.NOW)
        self.redeem(member, "GIFT-FUT-2", 200, redeemed_at=self.NOW + timedelta(seconds=1))
        self.redeem(member, "GIFT-FUT-3", 200, redeemed_at=self.NOW + timedelta(days=30))

        self.assertEqual({}, self.members())

        self.redeem(member, "GIFT-FUT-4", 200, redeemed_at=self.NOW - timedelta(seconds=1))

        self.assertEqual({member.member_number: 400}, self.members())

    def test_codes_that_are_not_redeemed_do_not_count(self) -> None:
        member = self.db.create_member()
        order = self.order(member, 400)
        self.add_code("GIFT-ACTIVE-1", redeemed_transaction_id=order.id)
        self.redeem(
            member,
            "GIFT-CANCELLED-1",
            400,
            status=GiftCode.Status.cancelled,
            cancelled_at=datetime(2026, 12, 2),
        )

        self.assertEqual({}, self.members())

    def test_membership_days_and_cancelled_actions_do_not_count(self) -> None:
        member = self.db.create_member()
        order = self.order(member, 100)
        content = db_session.query(TransactionContent).filter_by(transaction_id=order.id).one()
        for kwargs in (
            dict(action_type=ProductAction.ADD_MEMBERSHIP_DAYS, status=TransactionAction.Status.completed),
            dict(action_type=ProductAction.ADD_LABACCESS_DAYS, status=TransactionAction.Status.cancelled),
        ):
            db_session.add(TransactionAction(content_id=content.id, value=400, **kwargs))
        db_session.commit()
        self.redeem(member, "GIFT-ACT-1", redeemed_transaction_id=order.id)

        self.assertEqual({}, self.members())

    def test_days_are_not_added_across_members(self) -> None:
        first = self.db.create_member()
        second = self.db.create_member()
        self.redeem(first, "GIFT-SEP-1", 200)
        self.redeem(second, "GIFT-SEP-2", 200)

        self.assertEqual({}, self.members())

    def test_one_year_before_handles_29_february(self) -> None:
        self.assertEqual(date(2027, 1, 20), one_year_before(date(2028, 1, 20)))
        self.assertEqual(date(2027, 2, 28), one_year_before(date(2028, 2, 29)))


class GiftCodeCreateTest(GiftCodeAdminTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.package = self.db.create_product(
            category_id=self.category.id, name="Gift package", show=False, product_metadata={"gift_package": "access"}
        )
        db_session.commit()
        self.package_id = int(self.package.id)

    def tearDown(self) -> None:
        db_session.rollback()
        self.db.delete_product(self.package_id)
        super().tearDown()

    def create(self, **kwargs: Any) -> dict[str, Any]:
        values: dict[str, Any] = dict(product_id=self.package_id, valid_until=date(2028, 1, 20))
        values.update(kwargs)
        with frozen_today():
            return create_gift_code(**values)

    def refused(self, field: str, **kwargs: Any) -> None:
        with self.assertRaises(UnprocessableEntity) as cm:
            self.create(**kwargs)
        self.assertEqual(field, cm.exception.fields)
        self.assertEqual(0, db_session.query(GiftCode).count())

    def test_a_created_code_is_active_and_free_and_is_returned_as_the_read_route_does(self) -> None:
        created = self.create(giver_name=" Åsa ", receiver_name="Björn 🎁", note="  Tack\nför hjälpen ")
        db_session.commit()

        self.assertEqual(created, gift_code_entity.read(created["id"]))
        self.assertRegex(created["code"], f"^GIFT[{CODE_CHARACTERS}]{{8}}$")
        self.assertEqual("Gift package", created["product_name"])
        self.assertEqual(("active", "admin", False), (created["status"], created["source"], created["expired"]))
        self.assertEqual("2028-01-20", created["valid_until"])
        self.assertEqual(0, Decimal(created["price_paid"]))
        self.assertEqual(
            ("Åsa", "Björn 🎁", "Tack\nför hjälpen"),
            (created["giver_name"], created["receiver_name"], created["note"]),
        )
        self.assertIsNone(created["buyer_name"])
        stored = db_session.get(GiftCode, created["id"])
        self.assertLess(abs(utc_now() - stored.created_at), timedelta(minutes=1))

    def test_empty_and_blank_texts_are_stored_as_null(self) -> None:
        for value in (None, "", " \n "):
            with self.subTest(value=value):
                created = self.create(giver_name=value, receiver_name=value, note=value)
                self.assertEqual([None] * 3, [created[k] for k in ("giver_name", "receiver_name", "note")])

    def test_texts_may_be_as_long_as_the_limit_and_no_longer(self) -> None:
        for field, limit in (
            ("giver_name", MAX_NAME_LENGTH),
            ("receiver_name", MAX_NAME_LENGTH),
            ("note", MAX_CREATE_NOTE_LENGTH),
        ):
            with self.subTest(field=field):
                self.refused(field, **{field: "å" * (limit + 1)})
                self.assertEqual("å" * limit, self.create(**{field: " " + "å" * limit + " "})[field])
                db_session.query(GiftCode).delete()

    def test_only_a_gift_package_that_is_not_deleted_can_be_chosen(self) -> None:
        deleted = self.db.create_product(
            category_id=self.category.id,
            product_metadata={"gift_package": "access"},
            deleted_at=datetime(2026, 1, 1),
        )
        db_session.commit()

        for product_id in (self.product.id, deleted.id, 99999999):
            with self.subTest(product_id=product_id):
                self.refused("product_id", product_id=product_id)

    def test_valid_until_is_from_today_to_ten_years_ahead(self) -> None:
        for day in (date(2027, 1, 19), date(2037, 1, 21), date(2207, 1, 20)):
            with self.subTest(day=day):
                self.refused("valid_until", valid_until=day)
        for day in (TODAY, date(2037, 1, 20)):
            with self.subTest(day=day):
                self.assertEqual(day.isoformat(), self.create(valid_until=day)["valid_until"])

    def test_the_latest_day_on_a_leap_day_is_the_last_of_february(self) -> None:
        self.assertEqual(date(2038, 2, 28), latest_valid_until(date(2028, 2, 29)))

    def test_today_is_the_day_in_the_makerspace_and_not_in_utc(self) -> None:
        class JustAfterMidnightInStockholm(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return datetime(2027, 1, 19, 23, 30, tzinfo=timezone.utc).astimezone(tz)

        with patch("shop.gift_code_admin.datetime", JustAfterMidnightInStockholm):
            self.assertEqual("2027-01-20", create_options()["today"])
            with self.assertRaises(UnprocessableEntity):
                create_gift_code(self.package_id, date(2027, 1, 19))

    def test_the_options_have_hidden_packages_and_no_other_products(self) -> None:
        with frozen_today():
            options = create_options()

        self.assertEqual([dict(id=self.package_id, name="Gift package")], options["packages"])
        self.assertEqual(("2027-01-20", "2037-01-20"), (options["today"], options["latest_valid_until"]))

    def assert_no_package_with_metadata(self, metadata: Any) -> None:
        """The product is neither offered nor accepted, and the real package still is."""
        self.product.product_metadata = metadata
        db_session.commit()

        with frozen_today():
            self.assertEqual([dict(id=self.package_id, name="Gift package")], create_options()["packages"])
        self.refused("product_id", product_id=self.product.id)
        self.assertEqual(self.package_id, self.create()["product_id"])

    def test_a_product_with_null_as_metadata_is_not_a_package(self) -> None:
        self.assert_no_package_with_metadata(None)

    def test_a_product_with_a_list_as_metadata_is_not_a_package(self) -> None:
        self.assert_no_package_with_metadata(["gift_package"])

    def test_random_codes_differ_and_have_no_characters_that_look_alike(self) -> None:
        codes = {random_code() for _ in range(2000)}

        self.assertEqual(2000, len(codes))
        used = set("".join(code[4:] for code in codes))
        self.assertEqual(set(CODE_CHARACTERS), used)
        self.assertFalse(used & set("01OIL"))

    def test_a_taken_code_is_replaced_by_a_new_one(self) -> None:
        self.add_code("GIFT-TAKE-N222")
        with patch("shop.gift_code_admin.random_code", side_effect=["GIFTTAKEN222", "GIFTFREE2222"]):
            created = self.create()

        self.assertEqual("GIFTFREE2222", created["code"])

    def create_fails(self) -> str:
        """Create a code that fails, and return everything that was logged, raised or answered."""
        with patch("shop.gift_code_admin.random_code", return_value="GIFTTAKEN222") as drawn:
            with self.assertLogs(logger, DEBUG) as logs, self.app.test_request_context():
                with self.assertRaises(InternalServerError) as cm:
                    self.create()
                response = error_handler_api(cm.exception)
        self.draws = drawn.call_count
        self.assertEqual(500, cm.exception.code)
        self.assertIsNone(cm.exception.__cause__)
        return "\n".join([*logs.output, repr(cm.exception), str(cm.exception.message), response.get_data(as_text=True)])

    def test_it_gives_up_when_every_code_is_taken_without_showing_the_code(self) -> None:
        self.add_code("GIFTTAKEN222")

        text = self.create_fails()

        self.assertEqual(MAX_CODE_ATTEMPTS, self.draws)
        self.assertNotIn("TAKEN222", text)
        self.assertEqual(1, db_session.query(GiftCode).count())

    def test_another_database_error_is_not_retried_and_does_not_show_the_code(self) -> None:
        params = {"code": "GIFTTAKEN222"}
        error = OperationalError("INSERT INTO webshop_gift_codes ...", params, Exception(2013, "Lost connection"))
        self.assertIn("TAKEN222", str(error))

        with patch("sqlalchemy.orm.Session.flush", side_effect=error):
            text = self.create_fails()

        self.assertEqual(1, self.draws)
        self.assertIn("OperationalError", text)
        self.assertNotIn("TAKEN222", text)
