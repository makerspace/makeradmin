from datetime import date
from decimal import Decimal
from typing import Any
from uuid import uuid4

from service.db import db_session
from shop.models import GiftCode
from sqlalchemy import insert, text, update
from sqlalchemy.exc import DBAPIError
from test_aid.systest_base import SystestBase

CHECK_VIOLATED = 3819  # MySQL error for a failed check constraint.
DUPLICATE_ENTRY = 1062  # MySQL error for a duplicate key.
DATA_TOO_LONG = 1406  # MySQL error for a value longer than the column.
DATA_TRUNCATED = 1265  # MySQL error for a value that is not in an enum.


class GiftCodeConstraintTest(SystestBase):
    """
    The database refuses a gift code that is not in the form `normalise_gift_code` returns. These tests write
    around the model's validator, with Core statements, because that is how a code gets in without being normalised.
    """

    def setUp(self) -> None:
        super().setUp()
        self.category = self.db.create_category()
        self.product = self.db.create_product(category_id=self.category.id)
        db_session.commit()
        self.code_prefix = f"GIFTCHK{uuid4().hex[:8].upper()}"

    def tearDown(self) -> None:
        db_session.rollback()
        db_session.execute(text("DELETE FROM webshop_gift_codes WHERE product_id = :id"), {"id": self.product.id})
        self.db.delete_product(self.product.id)
        self.db.delete_category(self.category.id)
        db_session.commit()
        super().tearDown()

    def row(self, code: str, **kwargs: Any) -> dict[str, Any]:
        values: dict[str, Any] = dict(
            code=code,
            product_id=self.product.id,
            status=GiftCode.Status.active,
            source=GiftCode.Source.admin,
            valid_until=date(2027, 2, 28),
            price_paid=Decimal("0"),
        )
        values.update(kwargs)
        return values

    def insert_code(self, code: str) -> None:
        db_session.execute(insert(GiftCode).values(**self.row(code)))
        db_session.commit()

    def stored_codes(self) -> list[str]:
        return [
            c
            for (c,) in db_session.execute(
                text("SELECT code FROM webshop_gift_codes WHERE product_id = :id ORDER BY id"), {"id": self.product.id}
            )
        ]

    def assert_refused(self, code: str, *errors: int) -> None:
        """Assert that inserting the code fails with one of the MySQL errors (the check constraint by default)."""
        with self.assertRaises(DBAPIError) as cm:
            self.insert_code(code)
        db_session.rollback()
        self.assertIn(cm.exception.orig.args[0], errors or (CHECK_VIOLATED,))

    def test_normalised_code_is_accepted(self) -> None:
        self.insert_code(f"{self.code_prefix}AB12CD34")

        self.assertEqual([f"{self.code_prefix}AB12CD34"], self.stored_codes())

    def test_code_with_digits_only_is_accepted(self) -> None:
        # Digits have no upper case form, so the case test must not reject them.
        self.insert_code("0123456789")

        self.assertEqual(["0123456789"], self.stored_codes())

    def test_empty_code_is_refused(self) -> None:
        self.assert_refused("")

        self.assertEqual([], self.stored_codes())

    def test_longest_code_is_accepted_and_one_longer_is_refused(self) -> None:
        longest = (self.code_prefix + "A" * 32)[:32]
        self.insert_code(longest)

        self.assert_refused(longest + "B", DATA_TOO_LONG)

        self.assertEqual([longest], self.stored_codes())

    def test_non_ascii_upper_case_code_is_accepted(self) -> None:
        code = f"{self.code_prefix}ÅÄÖ"
        self.insert_code(code)

        self.assertEqual([code], self.stored_codes())

    def test_longest_code_of_two_byte_characters_is_accepted(self) -> None:
        # The column is 32 characters, not 32 bytes.
        code = "Å" * 32
        self.insert_code(code)

        self.assertEqual([code], self.stored_codes())

    def test_non_ascii_lower_case_code_is_refused(self) -> None:
        for code in (f"{self.code_prefix}åäö", f"{self.code_prefix}ÅäÖ", f"{self.code_prefix}é1"):
            with self.subTest(code=code):
                self.assert_refused(code)

        self.assertEqual([], self.stored_codes())

    def test_lower_case_code_is_refused(self) -> None:
        for code in (
            f"{self.code_prefix}ab12cd34",
            f"{self.code_prefix.lower()}AB12CD34",
            f"{self.code_prefix}Ab12CD34",
        ):
            with self.subTest(code=code):
                self.assert_refused(code)

        self.assertEqual([], self.stored_codes())

    def test_code_with_hyphen_is_refused(self) -> None:
        for code in (f"{self.code_prefix}-AB12-CD34", f"{self.code_prefix}AB12CD34-", f"-{self.code_prefix}AB12CD34"):
            with self.subTest(code=code):
                self.assert_refused(code)

        self.assertEqual([], self.stored_codes())

    def test_code_with_whitespace_is_refused(self) -> None:
        for name, char in {"space": " ", "tab": "\t", "newline": "\n", "no-break space": " "}.items():
            code = f"{self.code_prefix}AB12{char}CD34"
            with self.subTest(whitespace=name):
                self.assert_refused(code)

        self.assertEqual([], self.stored_codes())

    def test_hyphenated_form_of_existing_code_is_refused(self) -> None:
        # The unique key alone accepts this: the two strings differ, and a hyphen is not ignored by the collation.
        self.insert_code(f"{self.code_prefix}AB12CD34")

        self.assert_refused(f"{self.code_prefix}AB12-CD34")

        self.assertEqual([f"{self.code_prefix}AB12CD34"], self.stored_codes())

    def test_case_only_duplicate_of_existing_code_is_refused(self) -> None:
        self.insert_code(f"{self.code_prefix}AB12CD34")

        self.assert_refused(f"{self.code_prefix}ab12cd34", CHECK_VIOLATED, DUPLICATE_ENTRY)

        self.assertEqual([f"{self.code_prefix}AB12CD34"], self.stored_codes())

    def test_exact_duplicate_is_refused(self) -> None:
        self.insert_code(f"{self.code_prefix}AB12CD34")

        self.assert_refused(f"{self.code_prefix}AB12CD34", DUPLICATE_ENTRY)

    def test_code_that_differs_only_in_accents_is_a_duplicate(self) -> None:
        # The unique key uses an accent insensitive collation, so `Å` and `A` are the same letter there.
        self.insert_code(f"{self.code_prefix}AB12CD34")

        self.assert_refused(f"{self.code_prefix}ÅB12CD34", DUPLICATE_ENTRY)

        self.assertEqual([f"{self.code_prefix}AB12CD34"], self.stored_codes())

    def test_bulk_insert_with_one_bad_code_stores_nothing(self) -> None:
        rows = [
            self.row(f"{self.code_prefix}AAAA0001"),
            self.row(f"{self.code_prefix}-AAAA0002"),
        ]

        with self.assertRaises(DBAPIError) as cm:
            db_session.execute(insert(GiftCode), rows)
        db_session.rollback()
        self.assertEqual(CHECK_VIOLATED, cm.exception.orig.args[0])

        self.assertEqual([], self.stored_codes())

    def test_bulk_update_to_bad_code_is_refused(self) -> None:
        self.insert_code(f"{self.code_prefix}AB12CD34")

        for code in (f"{self.code_prefix}ab12cd34", f"{self.code_prefix}AB12-CD34", ""):
            with self.subTest(code=code):
                with self.assertRaises(DBAPIError) as cm:
                    db_session.execute(update(GiftCode).where(GiftCode.product_id == self.product.id).values(code=code))
                db_session.rollback()
                self.assertEqual(CHECK_VIOLATED, cm.exception.orig.args[0])

        self.assertEqual([f"{self.code_prefix}AB12CD34"], self.stored_codes())

    def test_status_redeemed_is_accepted_and_used_is_refused(self) -> None:
        for status in ("active", "redeemed", "cancelled"):
            with self.subTest(status=status):
                db_session.execute(
                    insert(GiftCode).values(**self.row(f"{self.code_prefix}{status.upper()}", status=status))
                )
                db_session.commit()

        with self.assertRaises(DBAPIError) as cm:
            db_session.execute(insert(GiftCode).values(**self.row(f"{self.code_prefix}USED", status="used")))
        db_session.rollback()
        self.assertEqual(DATA_TRUNCATED, cm.exception.orig.args[0])

        self.assertEqual(3, len(self.stored_codes()))
