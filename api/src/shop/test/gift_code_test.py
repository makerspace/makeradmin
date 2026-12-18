from datetime import date, datetime
from decimal import Decimal
from typing import Any

import membership.models
import shop.models
from service.db import db_session
from shop.models import GiftCode, GiftCodeAttempt, normalise_gift_code, stored_gift_code
from sqlalchemy.exc import IntegrityError
from test_aid.test_base import FlaskTestBase


class GiftCodeTest(FlaskTestBase):
    models = [membership.models, shop.models]

    def setUp(self) -> None:
        super().setUp()
        category = self.db.create_category()
        self.product = self.db.create_product(category_id=category.id)

    def add_code(self, code: str, **kwargs: Any) -> GiftCode:
        values: dict[str, Any] = dict(
            code=code,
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

    def test_create_code_with_only_required_fields(self) -> None:
        gift_code = self.add_code("GIFT-CREATE-0001")

        stored = db_session.get(GiftCode, gift_code.id)
        self.assertEqual("GIFTCREATE0001", stored.code)
        self.assertEqual(self.product.id, stored.product_id)
        self.assertEqual(GiftCode.Status.active, stored.status)
        self.assertEqual(GiftCode.Source.admin, stored.source)
        self.assertEqual(date(2027, 2, 28), stored.valid_until)
        self.assertEqual(Decimal("0"), stored.price_paid)
        self.assertIsInstance(stored.created_at, datetime)
        for optional in (
            "stripe_payment_id",
            "buyer_name",
            "buyer_email",
            "giver_name",
            "receiver_name",
            "note",
            "redeemed_by_member_id",
            "redeemed_at",
            "redeemed_transaction_id",
            "cancelled_by_member_id",
            "cancelled_at",
        ):
            self.assertIsNone(getattr(stored, optional), optional)

    def test_create_campaign_code_with_all_fields(self) -> None:
        member = self.db.create_member()
        transaction = self.db.create_transaction(
            member_id=member.member_id, amount=Decimal("1500"), status=shop.models.Transaction.Status.completed
        )
        redeemed_at = datetime(2027, 1, 5, 12, 30)
        gift_code = self.add_code(
            "GIFT-FULL-0001",
            source=GiftCode.Source.campaign,
            status=GiftCode.Status.redeemed,
            price_paid=Decimal("1499.50"),
            stripe_payment_id="pi_test_123",
            buyer_name="Bea Buyer",
            buyer_email="bea@example.com",
            giver_name="Bea",
            receiver_name="Rik",
            note="Gift for Rik",
            redeemed_by_member_id=member.member_id,
            redeemed_at=redeemed_at,
            redeemed_transaction_id=transaction.id,
        )

        stored = db_session.get(GiftCode, gift_code.id)
        self.assertEqual(GiftCode.Source.campaign, stored.source)
        self.assertEqual(GiftCode.Status.redeemed, stored.status)
        self.assertEqual(Decimal("1499.50"), Decimal(str(stored.price_paid)))
        self.assertEqual("pi_test_123", stored.stripe_payment_id)
        self.assertEqual("Bea Buyer", stored.buyer_name)
        self.assertEqual("bea@example.com", stored.buyer_email)
        self.assertEqual("Bea", stored.giver_name)
        self.assertEqual("Rik", stored.receiver_name)
        self.assertEqual("Gift for Rik", stored.note)
        self.assertEqual(member.member_id, stored.redeemed_by_member_id)
        self.assertEqual(redeemed_at, stored.redeemed_at)
        self.assertEqual(transaction.id, stored.redeemed_transaction_id)

    def test_cancelled_code_records_who_when_and_note(self) -> None:
        admin = self.db.create_member()
        cancelled_at = datetime(2027, 1, 6, 9, 0)
        gift_code = self.add_code(
            "GIFT-CANCEL-0001",
            status=GiftCode.Status.cancelled,
            cancelled_by_member_id=admin.member_id,
            cancelled_at=cancelled_at,
            note="Sent to the wrong person",
        )

        stored = db_session.get(GiftCode, gift_code.id)
        self.assertEqual(GiftCode.Status.cancelled, stored.status)
        self.assertEqual(admin.member_id, stored.cancelled_by_member_id)
        self.assertEqual(cancelled_at, stored.cancelled_at)
        self.assertEqual("Sent to the wrong person", stored.note)

    def test_code_is_normalised_when_stored(self) -> None:
        cases = {
            "gift-norm-0001": "GIFTNORM0001",
            "Gift-Norm-0002": "GIFTNORM0002",
            "GIFT NORM 0003": "GIFTNORM0003",
            "  gift - norm  -0004 ": "GIFTNORM0004",
            "giftnorm0005": "GIFTNORM0005",
            "GIFT\tNORM 0006": "GIFTNORM0006",
        }
        for typed, expected in cases.items():
            with self.subTest(typed=typed):
                gift_code = self.add_code(typed)
                self.assertEqual(expected, gift_code.code)
                self.assertEqual(expected, db_session.get(GiftCode, gift_code.id).code)

    def test_code_is_normalised_when_assigned_later(self) -> None:
        gift_code = self.add_code("GIFT-LATER-0001")
        gift_code.code = "gift-later-0002"
        db_session.commit()

        self.assertEqual("GIFTLATER0002", db_session.get(GiftCode, gift_code.id).code)

    def test_non_ascii_code_is_normalised(self) -> None:
        self.assertEqual("GIFTÅÄÖ0001", normalise_gift_code("gift-åäö 0001"))
        self.assertEqual("ÉCOLE", normalise_gift_code("école"))

    def test_repr_does_not_contain_the_code(self) -> None:
        gift_code = self.add_code("GIFT-REPR-0001")

        for text in (repr(gift_code), str(gift_code), f"{gift_code}", f"{gift_code!r}"):
            self.assertNotIn("GIFTREPR0001", text)
            self.assertNotIn("REPR", text)
        self.assertIn(f"id={gift_code.id}", repr(gift_code))
        self.assertIn("active", repr(gift_code))
        self.assertIn("2027-02-28", repr(gift_code))

    def test_normalise_gift_code_keeps_gift_prefix(self) -> None:
        self.assertEqual("GIFTAB12CD34", normalise_gift_code("GIFT-AB12-CD34"))
        self.assertEqual("AB12CD34", normalise_gift_code("ab12-cd34"))

    def test_characters_other_than_ascii_letters_and_digits_are_refused(self) -> None:
        # The upper case form of the long s and the dotless i is an ASCII letter, so they must be refused before that.
        for name, typed in {
            "accented capital": "GIFTÅ12",
            "accented lower case": "giftå12",
            "long s": "GIFT\u017f12",
            "dotless i": "g\u0131ft12",
            "full width letters": "\uff27\uff29\uff26\uff34\uff11\uff12",
            "arabic-indic digit": "GIFT\u066312",
            "underscore": "GIFT_12",
            "dot": "GIFT.12",
            "zero width space": "GIFT\u200b12",
            "emoji": "GIFT12\U0001f381",
        }.items():
            with self.subTest(name):
                with self.assertRaises(ValueError) as raised:
                    GiftCode(code=typed)
                self.assertNotIn(typed, str(raised.exception))
                self.assertNotIn(typed.upper(), str(raised.exception))

    def test_assigning_a_code_with_other_characters_is_refused_and_keeps_the_old_code(self) -> None:
        gift_code = self.add_code("GIFT-KEEP-0001")

        with self.assertRaises(ValueError):
            gift_code.code = "GIFTKEEP\u017f002"

        self.assertEqual("GIFTKEEP0001", gift_code.code)

    def test_ascii_letters_digits_and_separators_are_accepted(self) -> None:
        longest = "Z" * 16 + "9" * 16
        for typed, expected in {
            "0123456789": "0123456789",
            "gift\u20102027\u2212ab": "GIFT2027AB",
            longest.lower(): longest,
            " g i-f t ": "GIFT",
        }.items():
            with self.subTest(typed=typed):
                self.assertEqual(expected, GiftCode(code=typed).code)

    def test_code_longer_than_the_column_is_refused_with_a_fixed_message(self) -> None:
        longest = "A" * 16 + "7" * 16
        too_long = longest + "B"
        # Separators do not count towards the length, and the check is on what is stored.
        padded = " - ".join(too_long[i : i + 4] for i in range(0, len(too_long), 4))

        self.assertEqual(longest, GiftCode(code=longest).code)
        for typed in (too_long, too_long.lower(), padded, "A" * 500):
            with self.subTest(length=len(typed)):
                with self.assertRaises(ValueError) as raised:
                    GiftCode(code=typed)
                self.assertEqual("gift code is longer than 32 characters", str(raised.exception))

        gift_code = self.add_code("GIFT-KEEP-0002")
        with self.assertRaises(ValueError):
            gift_code.code = too_long
        self.assertEqual("GIFTKEEP0002", gift_code.code)

    def test_a_code_that_is_too_long_has_no_stored_form(self) -> None:
        self.assertEqual("A" * 32, stored_gift_code("a" * 32))
        self.assertIsNone(stored_gift_code("a" * 33))
        self.assertIsNone(stored_gift_code("Å" * 33))

    def test_code_without_characters_is_refused(self) -> None:
        for typed in ("", " ", "- -"):
            with self.subTest(typed=typed):
                with self.assertRaises(ValueError):
                    GiftCode(code=typed)

    def assert_duplicate_refused(self, first: str, second: str) -> None:
        self.add_code(first)
        with self.assertRaises(IntegrityError):
            self.add_code(second)
        db_session.rollback()

    def test_duplicate_code_is_refused(self) -> None:
        self.assert_duplicate_refused("GIFT-DUP-0001", "GIFT-DUP-0001")

    def test_codes_that_differ_only_in_case_are_duplicates(self) -> None:
        self.assert_duplicate_refused("GIFT-DUP-0002", "gift-dup-0002")

    def test_codes_that_differ_only_in_hyphens_and_spaces_are_duplicates(self) -> None:
        self.assert_duplicate_refused("GIFT-DUP-0003", "GIFTDUP0003")
        self.assert_duplicate_refused("GIFTDUP0004", "Gift Dup-0004")

    def test_refused_duplicate_leaves_first_code_unchanged(self) -> None:
        first = self.add_code("GIFT-DUP-0005", note="first")
        with self.assertRaises(IntegrityError):
            self.add_code("gift dup 0005", note="second")
        db_session.rollback()

        stored = db_session.query(GiftCode).filter(GiftCode.code == "GIFTDUP0005").all()
        self.assertEqual([first.id], [g.id for g in stored])
        self.assertEqual("first", stored[0].note)

    def test_different_codes_are_allowed(self) -> None:
        self.add_code("GIFT-DIFF-0001")
        self.add_code("GIFT-DIFF-0002")

    def test_record_failed_attempt_without_member(self) -> None:
        attempt = GiftCodeAttempt(ip_address="203.0.113.7")
        db_session.add(attempt)
        db_session.commit()

        stored = db_session.get(GiftCodeAttempt, attempt.id)
        self.assertIsNone(stored.member_id)
        self.assertEqual("203.0.113.7", stored.ip_address)
        self.assertIsInstance(stored.created_at, datetime)

    def test_record_failed_attempt_with_member_and_ipv6(self) -> None:
        member = self.db.create_member()
        ip = "2001:0db8:85a3:0000:0000:8a2e:0370:7334"
        attempt = GiftCodeAttempt(member_id=member.member_id, ip_address=ip)
        db_session.add(attempt)
        db_session.commit()

        stored = db_session.get(GiftCodeAttempt, attempt.id)
        self.assertEqual(member.member_id, stored.member_id)
        self.assertEqual(ip, stored.ip_address)

    def test_failed_attempt_requires_ip_address(self) -> None:
        db_session.add(GiftCodeAttempt())
        with self.assertRaises(IntegrityError):
            db_session.commit()
        db_session.rollback()
