from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional
from uuid import uuid4

from membership.models import Member
from service.db import db_session
from shop.gift_codes import delete_old_attempts, utc_now
from shop.models import GiftCode, GiftCodeAttempt, Product, Transaction
from shop.pay import cleanup_pending_members
from sqlalchemy import delete, event, insert, select, text, update
from sqlalchemy.exc import DBAPIError
from test_aid.systest_base import SystestBase

CHECK_VIOLATED = 3819  # MySQL error for a failed check constraint.
DUPLICATE_ENTRY = 1062  # MySQL error for a duplicate key.
DATA_TOO_LONG = 1406  # MySQL error for a value longer than the column.
CANNOT_DELETE_PARENT = 1451  # MySQL error for deleting a row that another row still references.
DATA_TRUNCATED = 1265  # MySQL error for a value that is not in an enum.


class GiftCodeConstraintTest(SystestBase):
    """
    The database refuses a gift code that is not in the form `stored_gift_code` returns: upper case ASCII letters and
    digits, at most 32. These tests write around the model's validator, with Core statements, because that is how a
    code gets in without being normalised.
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

    def test_only_one_check_constraint_is_left_on_the_code(self) -> None:
        names = [
            name
            for (name,) in db_session.execute(
                text(
                    "SELECT constraint_name FROM information_schema.table_constraints"
                    " WHERE table_schema = DATABASE() AND table_name = 'webshop_gift_codes'"
                    " AND constraint_type = 'CHECK'"
                )
            )
        ]

        self.assertEqual(["gift_codes_code_normalised"], names)

    def test_non_ascii_code_is_refused(self) -> None:
        # Upper case and lower case letters, and look-alikes of ASCII letters, none of which a typed code can match.
        for name, char in {
            "upper case a ring": "Å",
            "upper case a umlaut": "Ä",
            "upper case o umlaut": "Ö",
            "upper case e acute": "É",
            "lower case a ring": "å",
            "lower case e acute": "é",
            "long s": "\u017f",
            "dotless i": "\u0131",
            "full width letter": "\uff21",
            "arabic-indic digit": "\u0663",
            "greek capital alpha": "\u0391",
            "emoji": "\U0001f381",
        }.items():
            with self.subTest(name):
                self.assert_refused(f"{self.code_prefix}{char}12")

        self.assertEqual([], self.stored_codes())

    def test_two_byte_characters_are_refused_also_when_they_fit_the_column(self) -> None:
        self.assert_refused("Å" * 32)
        self.assert_refused("Å" * 33, DATA_TOO_LONG)

        self.assertEqual([], self.stored_codes())

    def test_ascii_punctuation_is_refused(self) -> None:
        for char in "_.,:/+=!@#$%^&*()[]{}<>?'\"`~|\\":
            with self.subTest(char=char):
                self.assert_refused(f"{self.code_prefix}{char}12")

        self.assertEqual([], self.stored_codes())

    def test_trailing_line_break_is_refused(self) -> None:
        for name, end in {"line feed": "\n", "carriage return": "\r", "crlf": "\r\n"}.items():
            with self.subTest(name):
                self.assert_refused(f"{self.code_prefix}AB12{end}")

        self.assertEqual([], self.stored_codes())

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

    def test_code_that_differs_only_in_accents_is_refused(self) -> None:
        # The unique key uses an accent insensitive collation, so `Å` and `A` are the same letter there. The check
        # refuses the accented code before the key is looked at.
        self.insert_code(f"{self.code_prefix}AB12CD34")

        self.assert_refused(f"{self.code_prefix}ÅB12CD34")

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


class GiftCodeForeignKeyTest(SystestBase):
    """
    Deleting a member or a transaction that a gift code or a failed attempt points to clears the reference and keeps
    the row. Registration hard-deletes pending members and their transactions (`cleanup_pending_members`), so a
    reference that blocked the delete would make every later signup fail.
    """

    def setUp(self) -> None:
        super().setUp()
        self.category = self.db.create_category()
        self.product = self.db.create_product(category_id=self.category.id)
        db_session.commit()
        self.code_prefix = f"GIFTFK{uuid4().hex[:8].upper()}"
        self.ip_address = uuid4().hex[:32]
        self.member_ids: list[int] = []

    def tearDown(self) -> None:
        db_session.rollback()
        db_session.execute(delete(GiftCode).where(GiftCode.product_id == self.product.id))
        db_session.execute(delete(GiftCodeAttempt).where(GiftCodeAttempt.ip_address == self.ip_address))
        db_session.execute(delete(Transaction).where(Transaction.member_id.in_(self.member_ids)))
        db_session.execute(delete(Member).where(Member.member_id.in_(self.member_ids)))
        self.db.delete_product(self.product.id)
        self.db.delete_category(self.category.id)
        db_session.commit()
        super().tearDown()

    def create_member(self, **kwargs: Any) -> int:
        member_id = self.db.create_member(**kwargs).member_id
        self.member_ids.append(member_id)
        return member_id

    def create_transaction(self, member_id: int) -> int:
        return self.db.create_transaction(member_id=member_id).id

    def create_code(self, suffix: str, **kwargs: Any) -> int:
        values: dict[str, Any] = dict(
            code=f"{self.code_prefix}{suffix}",
            product_id=self.product.id,
            status=GiftCode.Status.active,
            source=GiftCode.Source.admin,
            valid_until=date(2027, 2, 28),
            price_paid=Decimal("0"),
        )
        values.update(kwargs)
        code_id = db_session.execute(insert(GiftCode).values(**values)).inserted_primary_key[0]
        db_session.commit()
        return code_id

    def create_attempt(self, member_id: Optional[int]) -> int:
        attempt_id = db_session.execute(
            insert(GiftCodeAttempt).values(member_id=member_id, ip_address=self.ip_address)
        ).inserted_primary_key[0]
        db_session.commit()
        return attempt_id

    def gift_code_row(self, code_id: int) -> Optional[Any]:
        db_session.rollback()  # Read the committed state, not a snapshot from before the delete.
        return db_session.execute(select(GiftCode).where(GiftCode.id == code_id)).scalars().one_or_none()

    def attempt_row(self, attempt_id: int) -> Optional[Any]:
        db_session.rollback()
        return (
            db_session.execute(select(GiftCodeAttempt).where(GiftCodeAttempt.id == attempt_id)).scalars().one_or_none()
        )

    def test_deleting_the_redeeming_member_clears_redeemed_by_member_id(self) -> None:
        member_id = self.create_member()
        code_id = self.create_code("AAAA0001", status=GiftCode.Status.redeemed, redeemed_by_member_id=member_id)

        db_session.execute(delete(Member).where(Member.member_id == member_id))
        db_session.commit()

        code = self.gift_code_row(code_id)
        self.assertIsNotNone(code)
        self.assertIsNone(code.redeemed_by_member_id)
        self.assertEqual(GiftCode.Status.redeemed, code.status)

    def test_deleting_the_cancelling_member_clears_cancelled_by_member_id(self) -> None:
        member_id = self.create_member()
        code_id = self.create_code("AAAA0002", status=GiftCode.Status.cancelled, cancelled_by_member_id=member_id)

        db_session.execute(delete(Member).where(Member.member_id == member_id))
        db_session.commit()

        code = self.gift_code_row(code_id)
        self.assertIsNotNone(code)
        self.assertIsNone(code.cancelled_by_member_id)
        self.assertEqual(GiftCode.Status.cancelled, code.status)

    def test_deleting_the_redemption_transaction_clears_redeemed_transaction_id(self) -> None:
        member_id = self.create_member()
        transaction_id = self.create_transaction(member_id)
        code_id = self.create_code(
            "AAAA0003",
            status=GiftCode.Status.redeemed,
            redeemed_by_member_id=member_id,
            redeemed_transaction_id=transaction_id,
        )

        db_session.execute(delete(Transaction).where(Transaction.id == transaction_id))
        db_session.commit()

        code = self.gift_code_row(code_id)
        self.assertIsNotNone(code)
        self.assertIsNone(code.redeemed_transaction_id)
        self.assertEqual(member_id, code.redeemed_by_member_id)

    def test_deleting_the_member_of_an_attempt_clears_member_id(self) -> None:
        member_id = self.create_member()
        attempt_id = self.create_attempt(member_id)
        anonymous_attempt_id = self.create_attempt(None)

        db_session.execute(delete(Member).where(Member.member_id == member_id))
        db_session.commit()

        attempt = self.attempt_row(attempt_id)
        self.assertIsNotNone(attempt)
        self.assertIsNone(attempt.member_id)
        self.assertEqual(self.ip_address, attempt.ip_address)
        self.assertIsNotNone(self.attempt_row(anonymous_attempt_id))

    def test_deleting_a_member_leaves_codes_and_attempts_of_other_members(self) -> None:
        member_id = self.create_member()
        other_id = self.create_member()
        code_id = self.create_code("AAAA0004", redeemed_by_member_id=other_id)
        attempt_id = self.create_attempt(other_id)

        db_session.execute(delete(Member).where(Member.member_id == member_id))
        db_session.commit()

        self.assertEqual(other_id, self.gift_code_row(code_id).redeemed_by_member_id)
        self.assertEqual(other_id, self.attempt_row(attempt_id).member_id)

    def test_deleting_the_product_of_a_code_is_still_refused(self) -> None:
        # Only the member and transaction references are cleared. A code without its product would be useless.
        # The row is deleted directly, because the test helper's delete_product only marks the product as deleted.
        self.create_code("AAAA0005")

        with self.assertRaises(DBAPIError) as cm:
            db_session.execute(delete(Product).where(Product.id == self.product.id))
            db_session.commit()
        db_session.rollback()

        self.assertEqual(CANNOT_DELETE_PARENT, cm.exception.orig.args[0])

    def test_cleanup_pending_members_keeps_codes_and_attempts_of_a_stale_pending_member(self) -> None:
        two_hours_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=2)
        pending_id = self.create_member(pending_activation=True, created_at=two_hours_ago)
        transaction_id = self.create_transaction(pending_id)
        code_id = self.create_code(
            "AAAA0006",
            status=GiftCode.Status.redeemed,
            redeemed_by_member_id=pending_id,
            redeemed_transaction_id=transaction_id,
            cancelled_by_member_id=pending_id,
        )
        attempt_id = self.create_attempt(pending_id)

        cleanup_pending_members(f"{uuid4().hex}@example.com")
        db_session.commit()

        db_session.rollback()
        self.assertIsNone(db_session.get(Member, pending_id))
        self.assertIsNone(db_session.get(Transaction, transaction_id))
        code = self.gift_code_row(code_id)
        self.assertIsNotNone(code)
        self.assertIsNone(code.redeemed_by_member_id)
        self.assertIsNone(code.redeemed_transaction_id)
        self.assertIsNone(code.cancelled_by_member_id)
        attempt = self.attempt_row(attempt_id)
        self.assertIsNotNone(attempt)
        self.assertIsNone(attempt.member_id)


class GiftCodeAttemptIndexTest(SystestBase):
    """
    Every request that records an attempt deletes the attempts older than the retention, with a condition on the time
    only. The check is on the plan MySQL makes for the statement the code runs, with enough rows in the table for a
    full scan to look worse than a range.
    """

    def setUp(self) -> None:
        super().setUp()
        self.ip_address = uuid4().hex[:32]

    def tearDown(self) -> None:
        db_session.rollback()
        db_session.execute(delete(GiftCodeAttempt).where(GiftCodeAttempt.ip_address == self.ip_address))
        db_session.commit()
        super().tearDown()

    def statement_run_by_delete_old_attempts(self) -> tuple[str, Any]:
        statements: list[tuple[str, Any]] = []

        def record(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
            statements.append((statement, parameters))

        engine = db_session.get_bind()
        event.listen(engine, "before_cursor_execute", record)
        try:
            delete_old_attempts()
        finally:
            event.remove(engine, "before_cursor_execute", record)
        (deletes,) = [(s, p) for s, p in statements if s.startswith("DELETE FROM webshop_gift_code_attempts")]
        return deletes

    def test_the_delete_of_old_attempts_uses_an_index_on_the_time(self) -> None:
        now = utc_now()
        db_session.execute(
            insert(GiftCodeAttempt),
            [dict(member_id=None, ip_address=self.ip_address, created_at=now) for _ in range(500)],
        )
        db_session.commit()

        statement, parameters = self.statement_run_by_delete_old_attempts()
        # The call above deleted the old rows. Put one back, so that the plan is made for a delete that has a row to find.
        db_session.add(GiftCodeAttempt(member_id=None, ip_address=self.ip_address, created_at=now - timedelta(days=2)))
        db_session.commit()
        plan = db_session.connection().exec_driver_sql(f"EXPLAIN {statement}", parameters).mappings().all()
        db_session.rollback()

        self.assertEqual(1, len(plan), plan)
        self.assertEqual("gift_code_attempts_created_index", plan[0]["key"], plan)
        self.assertEqual("range", plan[0]["type"], plan)

    def test_the_index_on_the_time_has_the_time_alone(self) -> None:
        columns = db_session.execute(
            text(
                "SELECT COLUMN_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'webshop_gift_code_attempts' AND INDEX_NAME = 'gift_code_attempts_created_index' "
                "ORDER BY SEQ_IN_INDEX"
            )
        ).all()

        self.assertEqual([("created_at",)], [tuple(row) for row in columns])
