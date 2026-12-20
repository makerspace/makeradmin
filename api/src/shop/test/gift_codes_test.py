import logging
import re
import traceback
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional
from unittest.mock import patch
from uuid import uuid4

import core.models
import membership.models
import messages.models
import settings.models
import shop.gift_codes
import shop.models
from membership.models import Span
from messages.models import Message
from service.db import db_session
from service.error import InternalServerError, NotFound, log
from shop.gift_codes import (
    FAILED_ATTEMPT_RETENTION,
    FAILED_ATTEMPT_WINDOW,
    MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS,
    MAX_FAILED_ATTEMPTS_PER_MEMBER,
    GiftCodeNotFound,
    GiftCodeRateLimited,
    GiftCodeRefusal,
    GiftCodeRefused,
    lookup_gift_code,
    normalise_ip_address,
    redeem_gift_code,
)
from shop.models import (
    GiftCode,
    GiftCodeAttempt,
    Product,
    ProductAction,
    Transaction,
    TransactionAction,
    TransactionContent,
)
from sqlalchemy import event, text
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import OperationalError
from test_aid.test_base import FlaskTestBase

IP = "203.0.113.7"
OTHER_IP = "203.0.113.8"
TODAY = date(2027, 3, 10)


# Noon in Stockholm and in UTC, so the Stockholm date is TODAY, whatever time the tests run.
NOW = datetime(2027, 3, 10, 12, 0, tzinfo=timezone.utc)


def utc_now() -> datetime:
    return NOW.replace(tzinfo=None)


class GiftCodesTestBase(FlaskTestBase):
    models = [membership.models, messages.models, shop.models, core.models, settings.models]

    def setUp(self) -> None:
        super().setUp()
        self.db.create_category()
        self.set_time(NOW)

    def set_time(self, moment: datetime) -> None:
        patcher = patch("shop.gift_codes.current_time", return_value=moment)
        patcher.start()
        self.addCleanup(patcher.stop)

    def create_package(self, labaccess_days: Optional[int] = 60, membership_days: Optional[int] = None) -> Product:
        product = self.db.create_product(
            price=Decimal("1000"), show=False, product_metadata={"gift_package": f"package-{uuid4()}"}
        )
        if labaccess_days is not None:
            self.db.create_product_action(
                product_id=product.id, action_type=ProductAction.ADD_LABACCESS_DAYS, value=labaccess_days
            )
        if membership_days is not None:
            self.db.create_product_action(
                product_id=product.id, action_type=ProductAction.ADD_MEMBERSHIP_DAYS, value=membership_days
            )
        db_session.commit()
        return product

    def create_code(self, product: Product, **kwargs: Any) -> tuple[GiftCode, str]:
        """Returns the code row and the typed form of its code."""
        code = f"GIFT{uuid4().hex[:12].upper()}"
        values: dict[str, Any] = dict(
            code=code,
            product_id=product.id,
            source=GiftCode.Source.admin,
            valid_until=TODAY + timedelta(days=30),
            price_paid=Decimal("0"),
        )
        values.update(kwargs)
        gift_code = GiftCode(**values)
        db_session.add(gift_code)
        db_session.commit()
        return gift_code, code

    def create_member_with_base_membership(self, **kwargs: Any) -> membership.models.Member:
        member = self.db.create_member(**kwargs)
        self.db.create_span(
            member=member,
            type=Span.MEMBERSHIP,
            startdate=TODAY - timedelta(days=100),
            enddate=TODAY + timedelta(days=100),
        )
        return member

    def add_attempts(
        self, count: int, ip_address: str = IP, member_id: Optional[int] = None, age: timedelta = timedelta(minutes=5)
    ) -> None:
        for _ in range(count):
            db_session.add(GiftCodeAttempt(member_id=member_id, ip_address=ip_address, created_at=utc_now() - age))
        db_session.commit()

    def attempts(self) -> list[GiftCodeAttempt]:
        return db_session.query(GiftCodeAttempt).all()


class GiftCodeNormaliseTest(GiftCodesTestBase):
    def test_case_spaces_and_hyphens_in_the_typed_code_do_not_matter(self) -> None:
        product = self.create_package()
        self.create_code(product, code="GIFT-AB12-CD34")

        for typed in (
            "GIFTAB12CD34",
            "gift-ab12-cd34",
            "  Gift ab12\tCD34 ",
            "G-I-F-T-A-B-1-2-C-D-3-4",
            "gift--ab12 cd34",
        ):
            with self.subTest(typed=typed):
                self.assertEqual(product.id, lookup_gift_code(typed, None, IP).product.id)

    def test_dashes_that_look_like_hyphens_do_not_matter(self) -> None:
        product = self.create_package()
        self.create_code(product, code="GIFTAB12CD34")

        for name, dash in (
            ("hyphen", "\u2010"),
            ("non-breaking hyphen", "\u2011"),
            ("figure dash", "\u2012"),
            ("en dash", "\u2013"),
            ("em dash", "\u2014"),
            ("horizontal bar", "\u2015"),
            ("minus sign", "\u2212"),
        ):
            with self.subTest(name):
                self.assertEqual(product.id, lookup_gift_code(f"gift{dash}ab12{dash}cd34", None, IP).product.id)

    def test_characters_that_upper_case_to_ascii_letters_do_not_match(self) -> None:
        self.create_code(self.create_package(), code="GIFTAS12CD34")

        # The long s and the dotless i turn into the ASCII letters S and I when upper cased.
        for typed in ("GIFT-A\u017f12-CD34", "g\u0131ftas12cd34"):
            with self.subTest(typed=typed):
                with self.assertRaises(GiftCodeNotFound):
                    lookup_gift_code(typed, None, IP)

    def test_empty_and_blank_input_is_not_found(self) -> None:
        self.create_code(self.create_package())

        for typed in ("", "   ", "---", " - "):
            with self.subTest(typed=typed):
                with self.assertRaises(GiftCodeNotFound):
                    lookup_gift_code(typed, None, IP)

    def test_non_ascii_input_is_not_found(self) -> None:
        self.create_code(self.create_package(), code="GIFTAB12CD34")

        for typed in ("GIFTÅB12CD34", "gåva-ä", "ｇｉｆｔab12cd34", "GIFTAB12CD34​"):
            with self.subTest(typed=typed):
                with self.assertRaises(GiftCodeNotFound):
                    lookup_gift_code(typed, None, IP)

    def test_very_long_input_is_not_found(self) -> None:
        self.create_code(self.create_package())

        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("A" * 100_000, None, IP)
        self.assertEqual(1, len(self.attempts()))

    def test_longest_stored_code_is_found(self) -> None:
        product = self.create_package()
        code = "X" * 32
        self.create_code(product, code=code)

        self.assertEqual(product.id, lookup_gift_code(code.lower(), None, IP).product.id)


class GiftCodeLookupTest(GiftCodesTestBase):
    def test_active_code_gives_the_package_and_can_be_redeemed(self) -> None:
        product = self.create_package()
        _, code = self.create_code(product)

        result = lookup_gift_code(code, None, IP)

        self.assertEqual(product.id, result.product.id)
        self.assertTrue(result.can_redeem)
        self.assertIsNone(result.refusal)

    def test_lookup_does_not_change_the_code_or_create_orders(self) -> None:
        product = self.create_package()
        gift_code, code = self.create_code(product)
        member = self.create_member_with_base_membership()

        lookup_gift_code(code, member.member_id, IP)

        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.active, gift_code.status)
        self.assertIsNone(gift_code.redeemed_transaction_id)
        self.assertEqual(0, db_session.query(Transaction).count())
        self.assertEqual([], self.attempts())

    def test_result_has_nothing_about_the_buyer(self) -> None:
        product = self.create_package()
        _, code = self.create_code(
            product,
            buyer_name="Bea Buyer",
            buyer_email="bea@example.com",
            giver_name="Bea",
            receiver_name="Rik",
            note="For Rik",
            stripe_payment_id="pi_secret",
        )

        result = lookup_gift_code(code, None, IP)

        self.assertEqual({"product", "refusal"}, set(vars(result)))
        text = repr(result)
        for private in ("Bea", "bea@example.com", "Rik", "pi_secret", code):
            self.assertNotIn(private, text)

    def test_redeemed_cancelled_and_expired_are_told_apart(self) -> None:
        product = self.create_package()
        _, redeemed = self.create_code(product, status=GiftCode.Status.redeemed)
        _, cancelled = self.create_code(product, status=GiftCode.Status.cancelled)
        _, expired = self.create_code(product, valid_until=TODAY - timedelta(days=1))

        self.assertEqual(GiftCodeRefusal.redeemed, lookup_gift_code(redeemed, None, IP).refusal)
        self.assertEqual(GiftCodeRefusal.cancelled, lookup_gift_code(cancelled, None, IP).refusal)
        self.assertEqual(GiftCodeRefusal.expired, lookup_gift_code(expired, None, IP).refusal)
        self.assertFalse(lookup_gift_code(expired, None, IP).can_redeem)

    def test_redeemed_code_past_its_date_is_still_redeemed_and_cancelled_is_cancelled(self) -> None:
        product = self.create_package()
        _, redeemed = self.create_code(product, status=GiftCode.Status.redeemed, valid_until=TODAY - timedelta(days=5))
        _, cancelled = self.create_code(
            product, status=GiftCode.Status.cancelled, valid_until=TODAY - timedelta(days=5)
        )

        self.assertEqual(GiftCodeRefusal.redeemed, lookup_gift_code(redeemed, None, IP).refusal)
        self.assertEqual(GiftCodeRefusal.cancelled, lookup_gift_code(cancelled, None, IP).refusal)

    def test_valid_until_is_the_last_valid_day(self) -> None:
        product = self.create_package()
        _, last_day = self.create_code(product, valid_until=TODAY)
        _, day_before = self.create_code(product, valid_until=TODAY - timedelta(days=1))

        self.assertTrue(lookup_gift_code(last_day, None, IP).can_redeem)
        self.assertEqual(GiftCodeRefusal.expired, lookup_gift_code(day_before, None, IP).refusal)

    def test_unknown_code_is_not_found_and_counts_as_an_attempt(self) -> None:
        member = self.db.create_member()

        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("NOSUCHCODE", member.member_id, IP)

        (attempt,) = self.attempts()
        self.assertEqual(member.member_id, attempt.member_id)
        self.assertEqual(IP, attempt.ip_address)

    def test_refused_codes_do_not_count_as_attempts(self) -> None:
        product = self.create_package()
        _, redeemed = self.create_code(product, status=GiftCode.Status.redeemed)
        _, cancelled = self.create_code(product, status=GiftCode.Status.cancelled)
        _, expired = self.create_code(product, valid_until=TODAY - timedelta(days=1))

        for code in (redeemed, cancelled, expired):
            lookup_gift_code(code, None, IP)

        self.assertEqual([], self.attempts())

    def test_access_only_package_is_refused_for_member_without_base_membership(self) -> None:
        product = self.create_package(labaccess_days=60)
        _, code = self.create_code(product)
        member = self.db.create_member()

        result = lookup_gift_code(code, member.member_id, IP)

        self.assertEqual(GiftCodeRefusal.base_membership_required, result.refusal)
        self.assertFalse(result.can_redeem)

    def test_deleted_member_is_looked_up_like_a_visitor(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.db.create_member()
        member.deleted_at = utc_now()
        db_session.commit()

        result = lookup_gift_code(code, member.member_id, IP)

        # A member without base membership is refused, so this shows that the deleted member is not checked.
        self.assertTrue(result.can_redeem)
        self.assertIsNone(result.refusal)

    def test_failed_lookup_by_a_deleted_member_is_counted_by_ip_address_only(self) -> None:
        member = self.db.create_member()
        member.deleted_at = utc_now()
        db_session.commit()

        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("GIFT" + uuid4().hex[:12].upper(), member.member_id, IP)

        self.assertEqual([None], [attempt.member_id for attempt in self.attempts()])
        self.assertEqual([normalise_ip_address(IP)], [attempt.ip_address for attempt in self.attempts()])

    def test_failed_lookup_by_a_member_who_is_signing_up_is_counted_against_the_member(self) -> None:
        member = self.db.create_member(pending_activation=True)
        member.deleted_at = utc_now()
        db_session.commit()

        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("GIFT" + uuid4().hex[:12].upper(), member.member_id, IP)

        self.assertEqual([member.member_id], [attempt.member_id for attempt in self.attempts()])

    def test_member_who_is_signing_up_is_checked_for_base_membership_in_a_lookup(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.db.create_member(pending_activation=True)
        member.deleted_at = utc_now()
        db_session.commit()

        result = lookup_gift_code(code, member.member_id, IP)

        self.assertEqual(GiftCodeRefusal.base_membership_required, result.refusal)

    def test_access_only_package_is_not_refused_for_member_with_base_membership(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.create_member_with_base_membership()

        self.assertTrue(lookup_gift_code(code, member.member_id, IP).can_redeem)

    def test_expired_base_membership_does_not_count(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.db.create_member()
        self.db.create_span(
            member=member,
            type=Span.MEMBERSHIP,
            startdate=TODAY - timedelta(days=400),
            enddate=TODAY - timedelta(days=1),
        )

        self.assertEqual(GiftCodeRefusal.base_membership_required, lookup_gift_code(code, member.member_id, IP).refusal)

    def test_base_membership_ending_today_counts(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.db.create_member()
        self.db.create_span(member=member, type=Span.MEMBERSHIP, startdate=TODAY - timedelta(days=364), enddate=TODAY)

        self.assertTrue(lookup_gift_code(code, member.member_id, IP).can_redeem)

    def test_base_membership_that_starts_tomorrow_does_not_count(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.db.create_member()
        self.db.create_span(
            member=member,
            type=Span.MEMBERSHIP,
            startdate=TODAY + timedelta(days=1),
            enddate=TODAY + timedelta(days=365),
        )

        self.assertEqual(GiftCodeRefusal.base_membership_required, lookup_gift_code(code, member.member_id, IP).refusal)

    def test_base_membership_that_starts_today_counts(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.db.create_member()
        self.db.create_span(member=member, type=Span.MEMBERSHIP, startdate=TODAY, enddate=TODAY + timedelta(days=365))

        self.assertTrue(lookup_gift_code(code, member.member_id, IP).can_redeem)

    def test_deleted_base_membership_does_not_count(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.db.create_member()
        span = self.db.create_span(
            member=member,
            type=Span.MEMBERSHIP,
            startdate=TODAY - timedelta(days=100),
            enddate=TODAY + timedelta(days=100),
        )
        span.deleted_at = utc_now()
        db_session.commit()

        self.assertEqual(GiftCodeRefusal.base_membership_required, lookup_gift_code(code, member.member_id, IP).refusal)

    def test_lab_access_span_is_not_a_base_membership(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.db.create_member()
        self.db.create_span(
            member=member,
            type=Span.LABACCESS,
            startdate=TODAY - timedelta(days=100),
            enddate=TODAY + timedelta(days=100),
        )

        self.assertEqual(GiftCodeRefusal.base_membership_required, lookup_gift_code(code, member.member_id, IP).refusal)

    def test_starter_package_does_not_need_a_base_membership(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60, membership_days=365))
        member = self.db.create_member()

        self.assertTrue(lookup_gift_code(code, member.member_id, IP).can_redeem)

    def test_status_is_reported_before_the_base_membership(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60), status=GiftCode.Status.redeemed)
        member = self.db.create_member()

        self.assertEqual(GiftCodeRefusal.redeemed, lookup_gift_code(code, member.member_id, IP).refusal)


class GiftCodeRedeemTest(GiftCodesTestBase):
    def test_redeem_gives_a_completed_zero_kr_order_for_the_package(self) -> None:
        product = self.create_package(labaccess_days=60)
        gift_code, code = self.create_code(product)
        member = self.create_member_with_base_membership()

        redeem_gift_code(code, member.member_id, IP)

        (transaction,) = db_session.query(Transaction).all()
        self.assertEqual(member.member_id, transaction.member_id)
        self.assertEqual(Transaction.Status.completed, transaction.status)
        self.assertEqual(Decimal("0.00"), transaction.amount)
        (content,) = db_session.query(TransactionContent).all()
        self.assertEqual(transaction.id, content.transaction_id)
        self.assertEqual(product.id, content.product_id)
        self.assertEqual(1, content.count)
        self.assertEqual(Decimal("0.00"), content.amount)

        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.redeemed, gift_code.status)
        self.assertEqual(member.member_id, gift_code.redeemed_by_member_id)
        self.assertEqual(transaction.id, gift_code.redeemed_transaction_id)
        self.assertEqual(utc_now(), gift_code.redeemed_at)

    def test_redeemed_at_is_stored_in_whole_seconds_without_rounding_to_the_next_day(self) -> None:
        gift_code, code = self.create_code(self.create_package())
        member = self.create_member_with_base_membership()
        self.set_time(datetime(2027, 3, 10, 23, 59, 59, 600000, tzinfo=timezone.utc))

        redeem_gift_code(code, member.member_id, IP)

        db_session.refresh(gift_code)
        self.assertEqual(datetime(2027, 3, 10, 23, 59, 59), gift_code.redeemed_at)

    def test_redeem_returns_the_code_row(self) -> None:
        gift_code, code = self.create_code(self.create_package())
        member = self.create_member_with_base_membership()

        result = redeem_gift_code(code, member.member_id, IP)

        self.assertEqual(gift_code.id, result.id)
        self.assertEqual(GiftCode.Status.redeemed, result.status)

    def test_typed_form_does_not_matter(self) -> None:
        gift_code, _ = self.create_code(self.create_package(), code="GIFT-ZZ99-YY88")
        member = self.create_member_with_base_membership()

        redeem_gift_code(" gift zz99-yy88 ", member.member_id, IP)

        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.redeemed, gift_code.status)

    def test_lab_access_is_added_after_the_current_end_date(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.create_member_with_base_membership(labaccess_agreement_at=utc_now())
        current_end = date.today() + timedelta(days=20)
        self.db.create_span(
            member=member, type=Span.LABACCESS, startdate=date.today() - timedelta(days=10), enddate=current_end
        )

        redeem_gift_code(code, member.member_id, IP)

        spans = (
            db_session.query(Span)
            .filter(Span.member_id == member.member_id, Span.type == Span.LABACCESS)
            .order_by(Span.enddate)
            .all()
        )
        self.assertEqual(2, len(spans))
        self.assertEqual(current_end, spans[1].startdate)
        self.assertEqual(current_end + timedelta(days=60), spans[1].enddate)

    def test_lab_access_waits_for_the_signed_agreement(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.create_member_with_base_membership(labaccess_agreement_at=None)

        redeem_gift_code(code, member.member_id, IP)

        self.assertEqual(
            0, db_session.query(Span).filter(Span.member_id == member.member_id, Span.type == Span.LABACCESS).count()
        )
        (action,) = db_session.query(TransactionAction).all()
        self.assertEqual(TransactionAction.Status.pending, action.status)
        self.assertEqual(60, action.value)

    def test_starter_package_adds_membership_and_lab_access(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60, membership_days=365))
        member = self.db.create_member(labaccess_agreement_at=utc_now())

        redeem_gift_code(code, member.member_id, IP)

        spans = {span.type: span for span in db_session.query(Span).filter(Span.member_id == member.member_id).all()}
        self.assertEqual({Span.MEMBERSHIP, Span.LABACCESS}, set(spans))
        self.assertEqual(365, (spans[Span.MEMBERSHIP].enddate - spans[Span.MEMBERSHIP].startdate).days)
        self.assertEqual(60, (spans[Span.LABACCESS].enddate - spans[Span.LABACCESS].startdate).days)

    def test_receipt_email_is_queued_for_the_member(self) -> None:
        _, code = self.create_code(self.create_package())
        member = self.create_member_with_base_membership()

        redeem_gift_code(code, member.member_id, IP)

        messages = db_session.query(Message).filter(Message.member_id == member.member_id).all()
        self.assertEqual(1, len(messages))
        self.assertEqual("email", messages[0].recipient_type)
        self.assertEqual(member.email, messages[0].recipient)

    def test_second_redeem_of_the_same_code_is_refused_and_creates_nothing(self) -> None:
        gift_code, code = self.create_code(self.create_package())
        first = self.create_member_with_base_membership()
        second = self.create_member_with_base_membership()
        redeem_gift_code(code, first.member_id, IP)

        with self.assertRaises(GiftCodeRefused) as raised:
            redeem_gift_code(code, second.member_id, IP)

        self.assertEqual(GiftCodeRefusal.redeemed, raised.exception.reason)
        self.assertEqual(1, db_session.query(Transaction).count())
        db_session.refresh(gift_code)
        self.assertEqual(first.member_id, gift_code.redeemed_by_member_id)

    def test_same_member_cannot_redeem_the_code_twice(self) -> None:
        _, code = self.create_code(self.create_package())
        member = self.create_member_with_base_membership()
        redeem_gift_code(code, member.member_id, IP)

        with self.assertRaises(GiftCodeRefused):
            redeem_gift_code(code, member.member_id, IP)

        self.assertEqual(1, db_session.query(Transaction).count())

    def test_redeem_locks_the_code_row(self) -> None:
        _, code = self.create_code(self.create_package())
        member = self.create_member_with_base_membership()
        gift_code_selects: list[str] = []
        session = db_session()

        @event.listens_for(session, "do_orm_execute")
        def record(execute_state: Any) -> None:
            if execute_state.is_select and "FROM webshop_gift_codes" in str(execute_state.statement):
                gift_code_selects.append(str(execute_state.statement))

        self.addCleanup(event.remove, session, "do_orm_execute", record)

        redeem_gift_code(code, member.member_id, IP)

        self.assertTrue(gift_code_selects)
        for statement in gift_code_selects:
            self.assertIn("FOR UPDATE", statement)

    def test_redeem_locks_the_member_then_the_code_then_reads_the_package_actions_with_a_lock(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.create_member_with_base_membership()
        locking_selects: list[str] = []
        session = db_session()

        @event.listens_for(session, "do_orm_execute")
        def record(execute_state: Any) -> None:
            if execute_state.is_select:
                statement = str(execute_state.statement.compile(dialect=mysql.dialect()))
                if "FOR UPDATE" in statement or "FOR SHARE" in statement or "LOCK IN SHARE MODE" in statement:
                    locking_selects.append(statement)

        self.addCleanup(event.remove, session, "do_orm_execute", record)

        redeem_gift_code(code, member.member_id, IP)

        tables = [re.findall(r"FROM (\w+)", statement)[0] for statement in locking_selects]
        self.assertEqual(
            ["membership_members", "webshop_gift_codes", "webshop_product_actions"], tables[:3], msg=locking_selects
        )
        self.assertIn("FOR UPDATE", locking_selects[0])
        self.assertIn("FOR UPDATE", locking_selects[1])
        self.assertTrue("FOR SHARE" in locking_selects[2] or "LOCK IN SHARE MODE" in locking_selects[2])

    def test_unknown_code_is_not_found_and_counts_as_an_attempt(self) -> None:
        member = self.create_member_with_base_membership()

        with self.assertRaises(GiftCodeNotFound):
            redeem_gift_code("NOSUCHCODE", member.member_id, IP)

        (attempt,) = self.attempts()
        self.assertEqual(member.member_id, attempt.member_id)
        self.assertEqual(0, db_session.query(Transaction).count())

    def test_failed_attempt_is_kept_when_the_caller_rolls_back(self) -> None:
        member = self.create_member_with_base_membership()

        with self.assertRaises(GiftCodeNotFound):
            redeem_gift_code("NOSUCHCODE", member.member_id, IP)
        db_session.rollback()

        self.assertEqual(1, len(self.attempts()))

    def test_cancelled_and_expired_codes_are_refused_and_stay_as_they_are(self) -> None:
        product = self.create_package()
        cancelled, cancelled_code = self.create_code(product, status=GiftCode.Status.cancelled)
        expired, expired_code = self.create_code(product, valid_until=TODAY - timedelta(days=1))
        member = self.create_member_with_base_membership()

        for typed, reason in ((cancelled_code, GiftCodeRefusal.cancelled), (expired_code, GiftCodeRefusal.expired)):
            with self.assertRaises(GiftCodeRefused) as raised:
                redeem_gift_code(typed, member.member_id, IP)
            self.assertEqual(reason, raised.exception.reason)

        db_session.refresh(cancelled)
        db_session.refresh(expired)
        self.assertEqual(GiftCode.Status.cancelled, cancelled.status)
        self.assertEqual(GiftCode.Status.active, expired.status)
        self.assertEqual(0, db_session.query(Transaction).count())
        self.assertEqual([], self.attempts())

    def test_code_on_its_last_valid_day_can_be_redeemed(self) -> None:
        gift_code, code = self.create_code(self.create_package(), valid_until=TODAY)
        member = self.create_member_with_base_membership()

        redeem_gift_code(code, member.member_id, IP)

        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.redeemed, gift_code.status)

    def test_access_only_package_for_member_without_base_membership_is_refused_and_code_stays_active(self) -> None:
        gift_code, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.db.create_member()

        with self.assertRaises(GiftCodeRefused) as raised:
            redeem_gift_code(code, member.member_id, IP)

        self.assertEqual(GiftCodeRefusal.base_membership_required, raised.exception.reason)
        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.active, gift_code.status)
        self.assertIsNone(gift_code.redeemed_by_member_id)
        self.assertIsNone(gift_code.redeemed_transaction_id)
        self.assertEqual(0, db_session.query(Transaction).count())
        self.assertEqual([], self.attempts())

    def test_deleted_member_is_refused_like_a_missing_member_and_the_code_stays_active(self) -> None:
        gift_code, code = self.create_code(self.create_package())
        member = self.create_member_with_base_membership(labaccess_agreement_at=utc_now())
        member.deleted_at = utc_now()
        db_session.commit()
        spans_before = db_session.query(Span).filter(Span.member_id == member.member_id).count()

        with self.assertRaises(NotFound):
            redeem_gift_code(code, member.member_id, IP)

        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.active, gift_code.status)
        self.assertIsNone(gift_code.redeemed_by_member_id)
        self.assertIsNone(gift_code.redeemed_transaction_id)
        self.assertEqual(0, db_session.query(Transaction).count())
        self.assertEqual(spans_before, db_session.query(Span).filter(Span.member_id == member.member_id).count())
        self.assertEqual([], self.attempts())

        # The member is not blocked for good: once the member is back, the same code works.
        member.deleted_at = None
        db_session.commit()
        redeem_gift_code(code, member.member_id, IP)
        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.redeemed, gift_code.status)

    def test_member_who_is_signing_up_redeems_a_starter_code_and_is_activated(self) -> None:
        # register() creates the member like this and logs them in before the first order.
        gift_code, code = self.create_code(self.create_package(labaccess_days=60, membership_days=365))
        member = self.db.create_member(pending_activation=True, labaccess_agreement_at=utc_now())
        member.deleted_at = utc_now()
        db_session.commit()

        redeem_gift_code(code, member.member_id, IP)

        db_session.refresh(gift_code)
        db_session.refresh(member)
        self.assertEqual(GiftCode.Status.redeemed, gift_code.status)
        self.assertEqual(member.member_id, gift_code.redeemed_by_member_id)
        self.assertIsNone(member.deleted_at)
        self.assertFalse(member.pending_activation)
        span_types = {
            span.type
            for span in db_session.query(Span).filter(Span.member_id == member.member_id, Span.deleted_at.is_(None))
        }
        self.assertEqual({Span.MEMBERSHIP, Span.LABACCESS}, span_types)

    def test_member_who_is_signing_up_is_refused_an_access_only_code(self) -> None:
        gift_code, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.db.create_member(pending_activation=True, labaccess_agreement_at=utc_now())
        member.deleted_at = utc_now()
        db_session.commit()

        with self.assertRaises(GiftCodeRefused):
            redeem_gift_code(code, member.member_id, IP)

        db_session.refresh(gift_code)
        db_session.refresh(member)
        self.assertEqual(GiftCode.Status.active, gift_code.status)
        self.assertTrue(member.pending_activation)
        self.assertIsNotNone(member.deleted_at)

    def test_base_membership_that_starts_tomorrow_does_not_give_access_today(self) -> None:
        gift_code, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.db.create_member(labaccess_agreement_at=utc_now())
        self.db.create_span(
            member=member,
            type=Span.MEMBERSHIP,
            startdate=TODAY + timedelta(days=1),
            enddate=TODAY + timedelta(days=365),
        )

        with self.assertRaises(GiftCodeRefused) as raised:
            redeem_gift_code(code, member.member_id, IP)

        self.assertEqual(GiftCodeRefusal.base_membership_required, raised.exception.reason)
        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.active, gift_code.status)
        self.assertEqual(
            0, db_session.query(Span).filter(Span.member_id == member.member_id, Span.type == Span.LABACCESS).count()
        )

    def test_member_can_redeem_after_getting_a_base_membership(self) -> None:
        gift_code, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.db.create_member()
        with self.assertRaises(GiftCodeRefused):
            redeem_gift_code(code, member.member_id, IP)
        self.db.create_span(
            member=member,
            type=Span.MEMBERSHIP,
            startdate=TODAY - timedelta(days=1),
            enddate=TODAY + timedelta(days=364),
        )

        redeem_gift_code(code, member.member_id, IP)

        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.redeemed, gift_code.status)

    def test_everything_is_rolled_back_when_shipping_the_order_fails(self) -> None:
        gift_code, code = self.create_code(self.create_package())
        member = self.create_member_with_base_membership()

        with patch("shop.transactions.ship_orders", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                redeem_gift_code(code, member.member_id, IP)

        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.active, gift_code.status)
        self.assertIsNone(gift_code.redeemed_transaction_id)
        self.assertEqual(0, db_session.query(Transaction).count())
        self.assertEqual(0, db_session.query(TransactionContent).count())
        self.assertEqual(0, db_session.query(Message).count())

    def test_code_is_not_in_exceptions_or_reprs(self) -> None:
        product = self.create_package()
        gift_code, code = self.create_code(product, status=GiftCode.Status.redeemed)
        member = self.create_member_with_base_membership()

        with self.assertRaises(GiftCodeRefused) as refused:
            redeem_gift_code(code, member.member_id, IP)
        with self.assertRaises(GiftCodeNotFound) as not_found:
            redeem_gift_code("SECRETTYPEDCODE", member.member_id, IP)

        for text in (
            str(refused.exception),
            repr(refused.exception),
            str(not_found.exception),
            repr(not_found.exception),
            repr(gift_code),
            repr(self.attempts()[0]),
        ):
            self.assertNotIn(code, text)
            self.assertNotIn("SECRETTYPEDCODE", text)

    def test_code_is_not_logged(self) -> None:
        product = self.create_package()
        _, code = self.create_code(product)
        member = self.create_member_with_base_membership()

        with self.assertLogs(level="DEBUG") as logs:
            logging.getLogger("makeradmin").info("start")
            lookup_gift_code(code, member.member_id, IP)
            redeem_gift_code(code, member.member_id, IP)
            with self.assertRaises(GiftCodeNotFound):
                redeem_gift_code("SECRETTYPEDCODE", member.member_id, IP)

        output = "\n".join(logs.output)
        self.assertNotIn(code, output)
        self.assertNotIn("SECRETTYPEDCODE", output)


class GiftCodeAttemptLimitTest(GiftCodesTestBase):
    def test_limits_are_ten_per_member_and_thirty_per_ip_address_per_hour(self) -> None:
        self.assertEqual(10, MAX_FAILED_ATTEMPTS_PER_MEMBER)
        self.assertEqual(30, MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS)
        self.assertEqual(timedelta(hours=1), FAILED_ATTEMPT_WINDOW)
        self.assertEqual(timedelta(hours=24), FAILED_ATTEMPT_RETENTION)

    def test_member_is_refused_when_the_limit_is_reached(self) -> None:
        member = self.create_member_with_base_membership()
        self.add_attempts(MAX_FAILED_ATTEMPTS_PER_MEMBER, ip_address=OTHER_IP, member_id=member.member_id)

        with self.assertRaises(GiftCodeRateLimited):
            lookup_gift_code("NOSUCHCODE", member.member_id, IP)
        with self.assertRaises(GiftCodeRateLimited):
            redeem_gift_code("NOSUCHCODE", member.member_id, IP)

    def test_member_just_below_the_limit_is_still_allowed(self) -> None:
        member = self.create_member_with_base_membership()
        self.add_attempts(MAX_FAILED_ATTEMPTS_PER_MEMBER - 1, ip_address=OTHER_IP, member_id=member.member_id)

        with self.assertRaises(GiftCodeNotFound):
            redeem_gift_code("NOSUCHCODE", member.member_id, IP)
        # That was the tenth.
        with self.assertRaises(GiftCodeRateLimited):
            redeem_gift_code("NOSUCHCODE", member.member_id, IP)

    def test_valid_code_is_also_refused_while_limited(self) -> None:
        gift_code, code = self.create_code(self.create_package())
        member = self.create_member_with_base_membership()
        self.add_attempts(MAX_FAILED_ATTEMPTS_PER_MEMBER, ip_address=OTHER_IP, member_id=member.member_id)

        with self.assertRaises(GiftCodeRateLimited):
            redeem_gift_code(code, member.member_id, IP)
        with self.assertRaises(GiftCodeRateLimited):
            lookup_gift_code(code, member.member_id, IP)

        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.active, gift_code.status)
        self.assertEqual(0, db_session.query(Transaction).count())

    def test_other_members_are_not_limited_by_one_members_attempts(self) -> None:
        _, code = self.create_code(self.create_package())
        limited = self.create_member_with_base_membership()
        other = self.create_member_with_base_membership()
        self.add_attempts(MAX_FAILED_ATTEMPTS_PER_MEMBER, ip_address=OTHER_IP, member_id=limited.member_id)

        redeem_gift_code(code, other.member_id, IP)

    def test_ip_address_is_refused_when_the_limit_is_reached(self) -> None:
        _, code = self.create_code(self.create_package())
        self.add_attempts(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS, ip_address=IP)

        with self.assertRaises(GiftCodeRateLimited):
            lookup_gift_code(code, None, IP)
        with self.assertRaises(GiftCodeRateLimited):
            lookup_gift_code("NOSUCHCODE", None, IP)

    def test_ip_limit_counts_attempts_from_different_members(self) -> None:
        _, code = self.create_code(self.create_package())
        members = [self.create_member_with_base_membership() for _ in range(3)]
        for member in members:
            self.add_attempts(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS // 3, ip_address=IP, member_id=member.member_id)
        fresh = self.create_member_with_base_membership()

        with self.assertRaises(GiftCodeRateLimited):
            redeem_gift_code(code, fresh.member_id, IP)

    def test_other_ip_addresses_are_not_limited(self) -> None:
        self.add_attempts(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS, ip_address=IP)

        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("NOSUCHCODE", None, OTHER_IP)

    def test_ip_just_below_the_limit_is_still_allowed(self) -> None:
        self.add_attempts(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS - 1, ip_address=IP)

        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("NOSUCHCODE", None, IP)

    def test_attempts_older_than_the_window_do_not_count(self) -> None:
        member = self.create_member_with_base_membership()
        self.add_attempts(
            MAX_FAILED_ATTEMPTS_PER_MEMBER,
            ip_address=OTHER_IP,
            member_id=member.member_id,
            age=FAILED_ATTEMPT_WINDOW + timedelta(seconds=5),
        )
        self.add_attempts(
            MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS, ip_address=IP, age=FAILED_ATTEMPT_WINDOW + timedelta(seconds=5)
        )

        with self.assertRaises(GiftCodeNotFound):
            redeem_gift_code("NOSUCHCODE", member.member_id, IP)

    def test_limit_is_lifted_when_the_window_passes(self) -> None:
        member = self.create_member_with_base_membership()
        self.add_attempts(
            MAX_FAILED_ATTEMPTS_PER_MEMBER, ip_address=OTHER_IP, member_id=member.member_id, age=timedelta(minutes=59)
        )
        with self.assertRaises(GiftCodeRateLimited):
            lookup_gift_code("NOSUCHCODE", member.member_id, IP)

        self.set_time(NOW + timedelta(minutes=2))
        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("NOSUCHCODE", member.member_id, IP)

    def test_refused_attempt_is_not_recorded(self) -> None:
        member = self.create_member_with_base_membership()
        self.add_attempts(MAX_FAILED_ATTEMPTS_PER_MEMBER, ip_address=OTHER_IP, member_id=member.member_id)

        with self.assertRaises(GiftCodeRateLimited):
            redeem_gift_code("NOSUCHCODE", member.member_id, IP)

        self.assertEqual(MAX_FAILED_ATTEMPTS_PER_MEMBER, len(self.attempts()))

    def test_without_a_member_only_the_ip_address_counts(self) -> None:
        self.add_attempts(MAX_FAILED_ATTEMPTS_PER_MEMBER, ip_address=OTHER_IP, member_id=None)

        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("NOSUCHCODE", None, OTHER_IP)

    def test_unknown_code_without_member_is_recorded_with_the_ip_address(self) -> None:
        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("NOSUCHCODE", None, IP)

        (attempt,) = self.attempts()
        self.assertIsNone(attempt.member_id)
        self.assertEqual(IP, attempt.ip_address)
        self.assertEqual(utc_now(), attempt.created_at)

    def test_attempt_time_is_stored_in_whole_seconds(self) -> None:
        self.set_time(datetime(2027, 3, 10, 23, 59, 59, 600000, tzinfo=timezone.utc))

        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("NOSUCHCODE", None, IP)

        (attempt,) = self.attempts()
        self.assertEqual(datetime(2027, 3, 10, 23, 59, 59), attempt.created_at)

    def test_ipv6_addresses_in_the_same_64_network_share_the_limit(self) -> None:
        self.add_attempts(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS, ip_address="2001:db8:0:1::")

        for typed in ("2001:db8::1:0:0:0:1", "2001:0DB8:0000:0001:ffff:ffff:ffff:ffff", "2001:db8:0:1::"):
            with self.subTest(typed=typed):
                with self.assertRaises(GiftCodeRateLimited):
                    lookup_gift_code("NOSUCHCODE", None, typed)

        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("NOSUCHCODE", None, "2001:db8:0:2::1")

    def test_ipv6_attempts_are_recorded_as_the_64_network(self) -> None:
        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("NOSUCHCODE", None, "2001:DB8:0:0:0:0:0:1")

        (attempt,) = self.attempts()
        self.assertEqual("2001:db8::", attempt.ip_address)

    def test_ipv4_mapped_ipv6_address_counts_as_the_ipv4_address(self) -> None:
        self.add_attempts(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS, ip_address=IP)

        with self.assertRaises(GiftCodeRateLimited):
            lookup_gift_code("NOSUCHCODE", None, f"::ffff:{IP}")

    def test_longest_ip_address_is_recorded_and_counted(self) -> None:
        for typed, stored in (
            ("255.255.255.255", "255.255.255.255"),
            ("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", "ffff:ffff:ffff:ffff::"),
            ("0000:0000:0000:0000:0000:ffff:255.255.255.255", "255.255.255.255"),
        ):
            with self.subTest(typed=typed):
                db_session.query(GiftCodeAttempt).delete()
                db_session.commit()
                with self.assertRaises(GiftCodeNotFound):
                    lookup_gift_code("NOSUCHCODE", None, typed)
                (attempt,) = self.attempts()
                self.assertEqual(stored, attempt.ip_address)

    def test_text_that_is_not_an_ip_address_is_refused_without_recording_anything(self) -> None:
        for typed in ("", " ", "not an address", "203.0.113.256", "203.0.113.7/24", "2001:db8::1::2", "A" * 100):
            with self.subTest(typed=typed):
                with self.assertRaises(ValueError):
                    lookup_gift_code("NOSUCHCODE", None, typed)
        self.assertEqual([], self.attempts())

    def test_recording_an_attempt_deletes_attempts_older_than_24_hours(self) -> None:
        self.add_attempts(2, ip_address=OTHER_IP, age=FAILED_ATTEMPT_RETENTION + timedelta(minutes=1))
        self.add_attempts(1, ip_address=OTHER_IP, age=FAILED_ATTEMPT_RETENTION - timedelta(minutes=1))
        self.add_attempts(1, ip_address=OTHER_IP, age=timedelta(minutes=5))

        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("NOSUCHCODE", None, IP)

        remaining = sorted((attempt.ip_address, attempt.created_at) for attempt in self.attempts())
        self.assertEqual(3, len(remaining))
        self.assertEqual(1, len([a for a in self.attempts() if a.ip_address == IP]))
        for attempt in self.attempts():
            self.assertGreater(attempt.created_at, utc_now() - FAILED_ATTEMPT_RETENTION)

    def test_every_request_that_records_an_attempt_deletes_attempts_older_than_24_hours(self) -> None:
        product = self.create_package()
        _, active = self.create_code(product)
        _, cancelled = self.create_code(product, status=GiftCode.Status.cancelled)
        member = self.create_member_with_base_membership()

        def found() -> None:
            lookup_gift_code(active, None, IP)

        def refused_lookup() -> None:
            lookup_gift_code(cancelled, None, IP)

        def refused_redeem() -> None:
            with self.assertRaises(GiftCodeRefused):
                redeem_gift_code(cancelled, member.member_id, IP)

        def rate_limited() -> None:
            self.add_attempts(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS, ip_address=IP)
            with self.assertRaises(GiftCodeRateLimited):
                lookup_gift_code(active, None, IP)

        for name, request in (
            ("a known code", found),
            ("a refused lookup", refused_lookup),
            ("a refused redeem", refused_redeem),
            ("a rate limited request", rate_limited),
        ):
            with self.subTest(request=name):
                db_session.query(GiftCodeAttempt).delete()
                db_session.commit()
                self.add_attempts(2, ip_address=OTHER_IP, age=FAILED_ATTEMPT_RETENTION + timedelta(minutes=1))
                self.add_attempts(1, ip_address=OTHER_IP, age=FAILED_ATTEMPT_RETENTION - timedelta(minutes=1))

                request()

                db_session.expire_all()
                remaining = [attempt for attempt in self.attempts() if attempt.ip_address == OTHER_IP]
                self.assertEqual(1, len(remaining))
                self.assertGreater(remaining[0].created_at, utc_now() - FAILED_ATTEMPT_RETENTION)

    def test_a_request_that_is_not_recorded_deletes_nothing(self) -> None:
        self.add_attempts(1, ip_address=OTHER_IP, age=FAILED_ATTEMPT_RETENTION + timedelta(minutes=1))

        with self.assertRaises(ValueError):
            lookup_gift_code("NOSUCHCODE", None, "not an address")

        self.assertEqual(1, len(self.attempts()))


class GiftCodeStockholmDateTest(GiftCodesTestBase):
    def test_valid_until_is_compared_with_the_stockholm_date_in_winter(self) -> None:
        # 23:30 UTC on 9 March is 00:30 on 10 March in Stockholm (UTC+1).
        self.set_time(datetime(2027, 3, 9, 23, 30, tzinfo=timezone.utc))
        product = self.create_package()
        _, ends_in_utc_today = self.create_code(product, valid_until=date(2027, 3, 9))
        _, ends_in_stockholm_today = self.create_code(product, valid_until=date(2027, 3, 10))

        self.assertEqual(GiftCodeRefusal.expired, lookup_gift_code(ends_in_utc_today, None, IP).refusal)
        self.assertTrue(lookup_gift_code(ends_in_stockholm_today, None, IP).can_redeem)

    def test_valid_until_is_compared_with_the_stockholm_date_in_summer(self) -> None:
        # 22:30 UTC on 30 June is 00:30 on 1 July in Stockholm (UTC+2).
        self.set_time(datetime(2027, 6, 30, 22, 30, tzinfo=timezone.utc))
        product = self.create_package()
        _, ends_in_utc_today = self.create_code(product, valid_until=date(2027, 6, 30))
        _, ends_in_stockholm_today = self.create_code(product, valid_until=date(2027, 7, 1))

        self.assertEqual(GiftCodeRefusal.expired, lookup_gift_code(ends_in_utc_today, None, IP).refusal)
        self.assertTrue(lookup_gift_code(ends_in_stockholm_today, None, IP).can_redeem)

    def test_code_is_still_valid_late_in_the_evening_in_stockholm(self) -> None:
        # 22:30 UTC on 9 March is 23:30 on 9 March in Stockholm, still the last valid day.
        self.set_time(datetime(2027, 3, 9, 22, 30, tzinfo=timezone.utc))
        _, code = self.create_code(self.create_package(), valid_until=date(2027, 3, 9))
        member = self.create_member_with_base_membership()

        redeem_gift_code(code, member.member_id, IP)


class NormaliseIpAddressTest(GiftCodesTestBase):
    def test_ipv4_is_kept_and_ipv6_becomes_its_64_network(self) -> None:
        for typed, expected in (
            ("203.0.113.7", "203.0.113.7"),
            (" 203.0.113.7\n", "203.0.113.7"),
            ("2001:db8::1", "2001:db8::"),
            ("2001:DB8:0:0:0:0:0:1", "2001:db8::"),
            ("2001:db8:0:1:ffff:ffff:ffff:ffff", "2001:db8:0:1::"),
            ("2001:db8:0:1::", "2001:db8:0:1::"),
            ("::ffff:203.0.113.7", "203.0.113.7"),
            ("fe80::1%eth0", "fe80::"),
            ("::1", "::"),
        ):
            with self.subTest(typed=typed):
                self.assertEqual(expected, normalise_ip_address(typed))

    def test_the_result_fits_the_column(self) -> None:
        for typed in ("255.255.255.255", "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", "::ffff:255.255.255.255"):
            self.assertLessEqual(len(normalise_ip_address(typed)), 45)


class GiftCodeFreshStateTest(GiftCodesTestBase):
    def test_redeem_sees_a_status_that_changed_after_the_code_was_loaded(self) -> None:
        gift_code, code = self.create_code(self.create_package())
        member = self.create_member_with_base_membership()
        loaded = db_session.get(GiftCode, gift_code.id)
        self.assertEqual(GiftCode.Status.active, loaded.status)
        # Another request redeemed the code after this session loaded it.
        db_session.execute(
            text("UPDATE webshop_gift_codes SET status = 'redeemed' WHERE id = :id"), {"id": gift_code.id}
        )

        with self.assertRaises(GiftCodeRefused) as raised:
            redeem_gift_code(code, member.member_id, IP)

        self.assertEqual(GiftCodeRefusal.redeemed, raised.exception.reason)
        self.assertEqual(0, db_session.query(Transaction).count())

    def test_redeem_sees_a_code_that_was_cancelled_after_it_was_loaded(self) -> None:
        gift_code, code = self.create_code(self.create_package())
        member = self.create_member_with_base_membership()
        loaded = db_session.get(GiftCode, gift_code.id)
        self.assertEqual(GiftCode.Status.active, loaded.status)
        db_session.execute(
            text("UPDATE webshop_gift_codes SET status = 'cancelled' WHERE id = :id"), {"id": gift_code.id}
        )

        with self.assertRaises(GiftCodeRefused) as raised:
            redeem_gift_code(code, member.member_id, IP)

        self.assertEqual(GiftCodeRefusal.cancelled, raised.exception.reason)


class GiftCodePendingChangesTest(GiftCodesTestBase):
    """Redeeming ends the caller's transaction, so it refuses to start while the session has changes of its own."""

    def setUp(self) -> None:
        super().setUp()
        self.member = self.create_member_with_base_membership()
        db_session.commit()

    def test_a_changed_row_is_refused_and_not_committed(self) -> None:
        product = self.create_package()
        original_name = product.name
        product.name = "renamed by the caller"

        with self.assertRaises(RuntimeError):
            redeem_gift_code("NOSUCHCODE", self.member.member_id, IP)

        self.assertIn(product, db_session.dirty)
        db_session.rollback()
        self.assertEqual(original_name, db_session.get(Product, product.id).name)
        self.assertEqual([], self.attempts())

    def test_a_new_row_is_refused_and_not_committed(self) -> None:
        _, code = self.create_code(self.create_package())
        added = GiftCodeAttempt(member_id=None, ip_address=OTHER_IP, created_at=utc_now())
        db_session.add(added)

        with self.assertRaises(RuntimeError):
            redeem_gift_code(code, self.member.member_id, IP)

        self.assertIn(added, db_session.new)
        db_session.rollback()
        self.assertEqual([], self.attempts())
        self.assertEqual(0, db_session.query(Transaction).count())

    def test_a_deleted_row_is_refused_and_not_committed(self) -> None:
        product = self.create_package()
        action = db_session.query(ProductAction).filter(ProductAction.product_id == product.id).one()
        db_session.delete(action)

        with self.assertRaises(RuntimeError):
            redeem_gift_code("NOSUCHCODE", self.member.member_id, IP)

        self.assertIn(action, db_session.deleted)
        db_session.rollback()
        self.assertEqual(1, db_session.query(ProductAction).filter(ProductAction.product_id == product.id).count())

    def test_a_flushed_change_is_refused_and_not_committed(self) -> None:
        product = self.create_package()
        original_name = product.name
        product.name = "renamed by the caller"
        db_session.flush()
        self.assertEqual([], list(db_session.dirty))

        with self.assertRaises(RuntimeError):
            redeem_gift_code("NOSUCHCODE", self.member.member_id, IP)

        db_session.rollback()
        self.assertEqual(original_name, db_session.get(Product, product.id).name)
        self.assertEqual([], self.attempts())

    def test_a_flushed_change_does_not_save_a_redemption_either(self) -> None:
        product = self.create_package()
        _, code = self.create_code(product)
        original_name = product.name
        product.name = "renamed by the caller"
        db_session.flush()

        with self.assertRaises(RuntimeError):
            redeem_gift_code(code, self.member.member_id, IP)

        db_session.rollback()
        self.assertEqual(original_name, db_session.get(Product, product.id).name)
        self.assertEqual(0, db_session.query(Transaction).count())
        self.assertEqual(GiftCode.Status.active, db_session.query(GiftCode).one().status)

    def test_a_flushed_new_row_is_refused(self) -> None:
        db_session.add(GiftCodeAttempt(member_id=None, ip_address=OTHER_IP, created_at=utc_now()))
        db_session.flush()

        with self.assertRaises(RuntimeError):
            redeem_gift_code("NOSUCHCODE", self.member.member_id, IP)

        db_session.rollback()
        self.assertEqual([], self.attempts())

    def test_a_change_that_was_committed_or_rolled_back_does_not_count(self) -> None:
        product = self.create_package()
        _, code = self.create_code(product)
        product.name = "committed by the caller"
        db_session.flush()
        db_session.commit()
        db_session.get(Product, product.id).name = "rolled back by the caller"
        db_session.flush()
        db_session.rollback()

        redeem_gift_code(code, self.member.member_id, IP)

        self.assertEqual("committed by the caller", db_session.get(Product, product.id).name)

    def test_a_pending_code_that_duplicates_an_active_code_does_not_put_the_code_in_an_error(self) -> None:
        product = self.create_package()
        _, code = self.create_code(product)
        db_session.add(
            GiftCode(
                code=code,
                product_id=product.id,
                source=GiftCode.Source.admin,
                valid_until=TODAY,
                price_paid=Decimal("0"),
            )
        )

        with self.assertRaises(Exception) as raised:
            redeem_gift_code(code, self.member.member_id, IP)

        self.assertIsInstance(raised.exception, RuntimeError)
        for text_with_error in (str(raised.exception), repr(raised.exception)):
            self.assertNotIn(code, text_with_error)
        self.assertEqual([], self.attempts())

    def test_a_refused_call_does_not_use_up_an_attempt(self) -> None:
        product = self.create_package()
        product.name = "renamed by the caller"

        with self.assertRaises(RuntimeError):
            redeem_gift_code("NOSUCHCODE", self.member.member_id, IP)
        db_session.rollback()

        with self.assertRaises(GiftCodeNotFound):
            redeem_gift_code("NOSUCHCODE", self.member.member_id, IP)
        self.assertEqual(1, len(self.attempts()))

    def test_lookup_leaves_the_pending_changes_alone(self) -> None:
        product = self.create_package()
        _, code = self.create_code(product)
        product.name = "renamed by the caller"

        lookup_gift_code(code, self.member.member_id, IP)
        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("NOSUCHCODE", self.member.member_id, IP)

        self.assertIn(product, db_session.dirty)
        db_session.rollback()
        self.assertNotEqual("renamed by the caller", db_session.get(Product, product.id).name)


class GiftCodeDatabaseErrorTest(GiftCodesTestBase):
    """A database error carries the query's parameters, and the code is one of them."""

    def raise_database_error(self, *args: Any, **kwargs: Any) -> Any:
        raise OperationalError(
            "SELECT * FROM webshop_gift_codes WHERE code = %(code_1)s FOR UPDATE",
            {"code_1": "SECRETGIFTCODE"},
            Exception("(1205, 'Lock wait timeout exceeded; try restarting transaction')"),
        )

    def assert_error_has_no_code(self, error: BaseException) -> None:
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        for text_with_error in (str(error), repr(error), "".join(traceback.format_exception(error))):
            self.assertNotIn("SECRETGIFTCODE", text_with_error)

    def test_the_test_error_does_carry_the_code(self) -> None:
        with self.assertRaises(OperationalError) as raised:
            self.raise_database_error()
        self.assertIn("SECRETGIFTCODE", str(raised.exception))

    def test_lookup_error_does_not_carry_the_code(self) -> None:
        with patch("sqlalchemy.orm.Query.one_or_none", self.raise_database_error):
            with self.assertRaises(InternalServerError) as raised:
                lookup_gift_code("secret-gift-code", None, IP)

        self.assert_error_has_no_code(raised.exception)

    def test_redeem_error_does_not_carry_the_code(self) -> None:
        member = self.create_member_with_base_membership()

        with patch("sqlalchemy.orm.Query.one_or_none", self.raise_database_error):
            with self.assertRaises(InternalServerError) as raised:
                redeem_gift_code("secret-gift-code", member.member_id, IP)

        self.assert_error_has_no_code(raised.exception)

    def test_error_is_not_logged_with_the_code(self) -> None:
        with patch("sqlalchemy.orm.Query.one_or_none", self.raise_database_error):
            with self.assertRaises(InternalServerError) as raised:
                lookup_gift_code("secret-gift-code", None, IP)
        with self.assertLogs(level="DEBUG") as logs:
            logging.getLogger("makeradmin").info("start")
            # What the API's error handler logs for an error of this kind.
            log(raised.exception.level, raised.exception.log)

        self.assertNotIn("SECRETGIFTCODE", "\n".join(logs.output))
        self.assertIn("OperationalError", "\n".join(logs.output))

    def test_a_database_error_does_not_count_as_a_failed_attempt(self) -> None:
        with patch("sqlalchemy.orm.Query.one_or_none", self.raise_database_error):
            with self.assertRaises(InternalServerError):
                lookup_gift_code("secret-gift-code", None, IP)

        self.assertEqual([], self.attempts())


class GiftCodeAccessyTest(GiftCodesTestBase):
    """Door access is updated after the redemption is committed."""

    def setUp(self) -> None:
        super().setUp()
        secret = patch("multiaccessy.invite.ACCESSY_CLIENT_SECRET", "secret")
        sync = patch("multiaccessy.invite.sync")
        secret.start()
        self.sync = sync.start()
        self.addCleanup(secret.stop)
        self.addCleanup(sync.stop)

    def redeem_new_code(self) -> tuple[GiftCode, membership.models.Member]:
        gift_code, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.create_member_with_base_membership(labaccess_agreement_at=utc_now())
        redeem_gift_code(code, member.member_id, IP)
        return gift_code, member

    def test_accessy_is_updated_once_the_redemption_is_committed(self) -> None:
        # A rollback undoes everything that is not committed, so the redemption only survives if it was committed first.
        self.sync.side_effect = lambda member_id: db_session.rollback()

        gift_code, member = self.redeem_new_code()

        self.sync.assert_called_once_with(member_id=member.member_id)
        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.redeemed, gift_code.status)
        self.assertEqual(
            1, db_session.query(Span).filter(Span.member_id == member.member_id, Span.type == Span.LABACCESS).count()
        )
        self.assertEqual(1, db_session.query(Transaction).count())

    def test_the_redemption_stands_when_accessy_fails(self) -> None:
        self.sync.side_effect = RuntimeError("accessy is down")

        gift_code, member = self.redeem_new_code()

        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.redeemed, gift_code.status)
        self.assertEqual(
            1, db_session.query(Span).filter(Span.member_id == member.member_id, Span.type == Span.LABACCESS).count()
        )

    def test_accessy_is_not_updated_when_the_redemption_fails(self) -> None:
        gift_code, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.create_member_with_base_membership(labaccess_agreement_at=utc_now())

        with patch("shop.transactions.add_membership_days", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                redeem_gift_code(code, member.member_id, IP)

        self.sync.assert_not_called()
        db_session.refresh(gift_code)
        self.assertEqual(GiftCode.Status.active, gift_code.status)

    def test_accessy_is_not_updated_when_the_code_is_refused(self) -> None:
        _, code = self.create_code(self.create_package(), status=GiftCode.Status.redeemed)
        member = self.create_member_with_base_membership(labaccess_agreement_at=utc_now())

        with self.assertRaises(GiftCodeRefused):
            redeem_gift_code(code, member.member_id, IP)

        self.sync.assert_not_called()

    def test_accessy_is_not_updated_when_the_package_gives_no_lab_access(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=None, membership_days=365))
        member = self.create_member_with_base_membership(labaccess_agreement_at=utc_now())

        with patch("shop.gift_codes.ensure_accessy_labaccess") as ensure_accessy_labaccess:
            redeem_gift_code(code, member.member_id, IP)

        ensure_accessy_labaccess.assert_not_called()

    def test_accessy_is_not_updated_while_the_lab_access_waits_for_the_agreement(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60))
        member = self.create_member_with_base_membership(labaccess_agreement_at=None)

        with patch("shop.gift_codes.ensure_accessy_labaccess") as ensure_accessy_labaccess:
            redeem_gift_code(code, member.member_id, IP)

        ensure_accessy_labaccess.assert_not_called()
        self.assertEqual(
            0, db_session.query(Span).filter(Span.member_id == member.member_id, Span.type == Span.LABACCESS).count()
        )

    def test_accessy_is_updated_for_a_package_with_both_membership_and_lab_access(self) -> None:
        _, code = self.create_code(self.create_package(labaccess_days=60, membership_days=365))
        member = self.db.create_member(labaccess_agreement_at=utc_now())

        with patch("shop.gift_codes.ensure_accessy_labaccess") as ensure_accessy_labaccess:
            redeem_gift_code(code, member.member_id, IP)

        ensure_accessy_labaccess.assert_called_once_with(member.member_id)

    def test_the_warning_when_accessy_fails_has_the_error_type_and_not_its_text(self) -> None:
        self.sync.side_effect = RuntimeError("response with name Bea Buyer and phone 0701234567")

        with self.assertLogs("makeradmin", level="WARNING") as logs:
            self.redeem_new_code()

        warnings = "\n".join(logs.output)
        self.assertIn("failed to ensure accessy labaccess", warnings)
        self.assertIn("RuntimeError", warnings)
        self.assertNotIn("Bea Buyer", warnings)
        self.assertNotIn("0701234567", warnings)
