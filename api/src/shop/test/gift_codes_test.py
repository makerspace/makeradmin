import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional
from unittest.mock import patch
from uuid import uuid4

import core.models
import membership.models
import messages.models
import shop.gift_codes
import shop.models
from membership.models import Span
from messages.models import Message
from service.db import db_session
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
from sqlalchemy import event
from test_aid.test_base import FlaskTestBase

IP = "203.0.113.7"
OTHER_IP = "203.0.113.8"
TODAY = date(2027, 3, 10)


# Noon in Stockholm and in UTC, so the Stockholm date is TODAY, whatever time the tests run.
NOW = datetime(2027, 3, 10, 12, 0, tzinfo=timezone.utc)


def utc_now() -> datetime:
    return NOW.replace(tzinfo=None)


class GiftCodesTestBase(FlaskTestBase):
    models = [membership.models, messages.models, shop.models, core.models]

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

    def test_longest_ip_address_is_recorded_and_counted(self) -> None:
        ipv6 = "0000:0000:0000:0000:0000:ffff:255.255.255.255"
        self.assertEqual(45, len(ipv6))

        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code("NOSUCHCODE", None, ipv6)

        (attempt,) = self.attempts()
        self.assertEqual(ipv6, attempt.ip_address)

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
