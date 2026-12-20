import threading
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Optional
from unittest.mock import patch
from uuid import uuid4

import shop.gift_codes
import shop.transactions
from membership.models import Member, Span
from service.config import get_mysql_config
from service.db import create_mysql_engine, db_session, db_session_factory
from service.error import InternalServerError
from shop.gift_codes import (
    MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS,
    MAX_FAILED_ATTEMPTS_PER_MEMBER,
    GiftCodeNotFound,
    GiftCodeRateLimited,
    GiftCodeRefusal,
    GiftCodeRefused,
    lookup_gift_code,
    normalise_ip_address,
    redeem_gift_code,
    stockholm_today,
    utc_now,
)
from shop.models import GiftCode, GiftCodeAttempt, ProductAction, Transaction
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_aid.systest_base import SystestBase

LOCK_WAIT_TIMEOUT = 1205  # MySQL error for giving up on waiting for a row lock.


class GiftCodesMysqlTest(SystestBase):
    """The gift code functions against MySQL, which the unit tests cannot cover: collation, locking and datetimes."""

    def setUp(self) -> None:
        super().setUp()
        self.category = self.db.create_category()
        self.product = self.db.create_product(
            category_id=self.category.id, show=False, product_metadata={"gift_package": f"test-{uuid4()}"}
        )
        self.db.create_product_action(
            product_id=self.product.id, action_type=ProductAction.ADD_LABACCESS_DAYS, value=60
        )
        db_session.commit()
        # A documentation address range, a different /64 network for every test, so tests that run in parallel do not
        # share limits. Attempts are stored by network, so that is the form to delete them by.
        self.ip_address = f"2001:db8:{uuid4().hex[:4]}:{uuid4().hex[:4]}::1"
        self.stored_ip_address = normalise_ip_address(self.ip_address)
        self.member = self.db.create_member(labaccess_agreement_at=utc_now())
        self.db.create_span(
            member=self.member,
            type=Span.MEMBERSHIP,
            startdate=stockholm_today() - timedelta(days=10),
            enddate=stockholm_today() + timedelta(days=300),
        )

    def tearDown(self) -> None:
        db_session.rollback()
        db_session.execute(text("DELETE FROM webshop_gift_codes WHERE product_id = :id"), {"id": self.product.id})
        db_session.execute(
            text("DELETE FROM webshop_gift_code_attempts WHERE ip_address = :ip OR member_id = :member_id"),
            {"ip": self.stored_ip_address, "member_id": self.member.member_id},
        )
        self.db.delete_product(self.product.id)
        self.db.delete_category(self.category.id)
        db_session.commit()
        super().tearDown()

    def create_code(self, code: str, **kwargs: Any) -> GiftCode:
        values: dict[str, Any] = dict(
            code=code,
            product_id=self.product.id,
            source=GiftCode.Source.admin,
            valid_until=stockholm_today(),
            price_paid=Decimal("0"),
        )
        values.update(kwargs)
        gift_code = GiftCode(**values)
        db_session.add(gift_code)
        db_session.commit()
        return gift_code

    def test_redeem_completes_the_order_and_marks_the_code(self) -> None:
        started_on = utc_now().date()
        code = f"GIFT{uuid4().hex[:16].upper()}"
        gift_code = self.create_code(code)

        redeem_gift_code(f" {code[:4].lower()}-{code[4:]} ", self.member.member_id, self.ip_address)

        db_session.expire_all()
        gift_code = db_session.get(GiftCode, gift_code.id)
        self.assertEqual(GiftCode.Status.redeemed, gift_code.status)
        self.assertEqual(self.member.member_id, gift_code.redeemed_by_member_id)
        self.assertIsNotNone(gift_code.redeemed_at)
        transaction = db_session.get(Transaction, gift_code.redeemed_transaction_id)
        self.assertEqual(Transaction.Status.completed, transaction.status)
        self.assertEqual(Decimal("0.00"), transaction.amount)
        labaccess = (
            db_session.query(Span).filter(Span.member_id == self.member.member_id, Span.type == Span.LABACCESS).one()
        )
        # Shipping counts days from the UTC date, which is not always the Stockholm date.
        self.assertIn(labaccess.startdate, {started_on, utc_now().date()})
        self.assertEqual(timedelta(days=60), labaccess.enddate - labaccess.startdate)

        with self.assertRaises(GiftCodeRefused) as raised:
            redeem_gift_code(code, self.member.member_id, self.ip_address)
        self.assertEqual(GiftCodeRefusal.redeemed, raised.exception.reason)

    def test_redeemed_just_before_midnight_is_stored_on_that_day(self) -> None:
        # A day in the past: redeeming deletes the attempts older than a day before the pinned time, and a pinned time
        # in the future would delete the attempts that tests running at the same moment are counting.
        self.db.create_span(
            member=self.member,
            type=Span.MEMBERSHIP,
            startdate=date(2020, 1, 1),
            enddate=date(2020, 12, 31),
        )
        code = f"GIFT{uuid4().hex[:16].upper()}"
        gift_code = self.create_code(code, valid_until=date(2020, 3, 11))

        # 23:59:59.6 UTC is 00:59:59.6 on 11 March in Stockholm, still the last day the code can be redeemed.
        with patch(
            "shop.gift_codes.current_time", return_value=datetime(2020, 3, 10, 23, 59, 59, 600000, tzinfo=timezone.utc)
        ):
            redeem_gift_code(code, self.member.member_id, self.ip_address)

        db_session.expire_all()
        gift_code = db_session.get(GiftCode, gift_code.id)
        self.assertEqual(datetime(2020, 3, 10, 23, 59, 59), gift_code.redeemed_at)

    def test_valid_until_today_is_redeemable_and_yesterday_is_expired(self) -> None:
        last_day = f"GIFT{uuid4().hex[:16].upper()}"
        expired = f"GIFT{uuid4().hex[:16].upper()}"
        self.create_code(last_day, valid_until=stockholm_today())
        self.create_code(expired, valid_until=stockholm_today() - timedelta(days=1))

        self.assertTrue(lookup_gift_code(last_day, None, self.ip_address).can_redeem)
        self.assertEqual(GiftCodeRefusal.expired, lookup_gift_code(expired, None, self.ip_address).refusal)

    def test_typed_code_with_accents_does_not_match_an_ascii_code(self) -> None:
        code = f"AAAA{uuid4().hex[:12].upper()}"
        self.create_code(code)
        accented = f"ÅÄÀÁ{code[4:]}"

        # The table's collation ignores accents, so the database itself would return the row.
        matches = db_session.execute(
            text("SELECT COUNT(*) FROM webshop_gift_codes WHERE code = :code"), {"code": accented}
        ).scalar()
        self.assertEqual(1, matches)

        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code(accented, None, self.ip_address)
        with self.assertRaises(GiftCodeNotFound):
            redeem_gift_code(accented, self.member.member_id, self.ip_address)
        self.assertEqual(
            GiftCode.Status.active, db_session.query(GiftCode.status).filter(GiftCode.code == code).scalar()
        )

    def test_failed_attempts_are_counted_per_ip_address_and_old_ones_deleted(self) -> None:
        old = utc_now() - timedelta(hours=25)
        db_session.add(GiftCodeAttempt(member_id=None, ip_address=self.stored_ip_address, created_at=old))
        db_session.commit()

        for _ in range(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS):
            with self.assertRaises(GiftCodeNotFound):
                lookup_gift_code(f"NOSUCH{uuid4().hex[:8].upper()}", None, self.ip_address)
        with self.assertRaises(GiftCodeRateLimited):
            lookup_gift_code(f"NOSUCH{uuid4().hex[:8].upper()}", None, self.ip_address)

        db_session.expire_all()
        created = [
            created_at
            for (created_at,) in db_session.query(GiftCodeAttempt.created_at).filter(
                GiftCodeAttempt.ip_address == self.stored_ip_address
            )
        ]
        self.assertEqual(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS, len(created))
        self.assertTrue(all(created_at > old for created_at in created))

    def run_in_threads(self, functions: list[Callable[[], Any]]) -> list[Any]:
        """
        Run every function in a thread of its own, each with its own database session, starting at the same moment.
        Returns what each returned, or the exception it raised.
        """
        start = threading.Barrier(len(functions))
        results: list[Any] = [None] * len(functions)

        def run(index: int) -> None:
            try:
                start.wait(timeout=30)
                results[index] = functions[index]()
            except Exception as e:
                results[index] = e
            finally:
                db_session.remove()

        threads = [threading.Thread(target=run, args=(index,)) for index in range(len(functions))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
        return results

    def use_short_lock_wait(self) -> None:
        """
        Make a lock wait on this session fail after a second. The setting stays on the connection after it goes back
        to the pool, so the pool is emptied when the test ends.
        """
        self.addCleanup(lambda: db_session.get_bind().dispose())
        self.addCleanup(db_session.rollback)
        db_session.execute(text("SET SESSION innodb_lock_wait_timeout = 1"))

    def test_lock_wait_timeout_does_not_carry_the_code(self) -> None:
        code = f"GIFT{uuid4().hex[:16].upper()}"
        self.create_code(code)
        self.use_short_lock_wait()

        with db_session_factory() as other_request:
            other_request.query(GiftCode).filter(GiftCode.code == code).with_for_update().one()
            with self.assertRaises(InternalServerError) as raised:
                redeem_gift_code(code, self.member.member_id, self.ip_address)
            other_request.rollback()

        error = raised.exception
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        for text_with_error in (str(error), repr(error), str(error.log), "".join(traceback.format_exception(error))):
            self.assertNotIn(code, text_with_error)
        self.assertEqual(
            GiftCode.Status.active, db_session.query(GiftCode.status).filter(GiftCode.code == code).scalar()
        )
        self.assertEqual(0, db_session.query(GiftCodeAttempt).filter_by(member_id=self.member.member_id).count())

    def test_recording_a_miss_does_not_commit_or_roll_back_what_the_caller_has_pending(self) -> None:
        # An unrelated row, so that the test does not wait for the lock the pending change takes.
        db_session.execute(
            text("UPDATE webshop_products SET name = 'pending name' WHERE id = :id"), {"id": self.product.id}
        )
        original_name = self.product.name

        with self.assertRaises(GiftCodeNotFound):
            lookup_gift_code(f"NOSUCH{uuid4().hex[:8].upper()}", self.member.member_id, self.ip_address)

        with db_session_factory() as other_request:
            self.assertEqual(
                1, other_request.query(GiftCodeAttempt).filter_by(ip_address=self.stored_ip_address).count()
            )
            self.assertEqual(
                original_name,
                other_request.execute(
                    text("SELECT name FROM webshop_products WHERE id = :id"), {"id": self.product.id}
                ).scalar(),
            )
        # The change is still pending in the caller's transaction, so the caller can roll it back.
        self.assertEqual(
            "pending name",
            db_session.execute(
                text("SELECT name FROM webshop_products WHERE id = :id"), {"id": self.product.id}
            ).scalar(),
        )
        db_session.rollback()
        self.assertEqual(
            original_name,
            db_session.execute(
                text("SELECT name FROM webshop_products WHERE id = :id"), {"id": self.product.id}
            ).scalar(),
        )

    def test_failed_attempts_at_the_same_moment_all_get_an_answer(self) -> None:
        # The attempts are inserted and old ones deleted in the same table, which can deadlock under REPEATABLE READ.
        self.use_repeatable_read()
        results = self.run_in_threads(
            [lambda: lookup_gift_code(f"NOSUCH{uuid4().hex[:8].upper()}", None, self.ip_address) for _ in range(8)]
        )

        for result in results:
            self.assertIsInstance(result, GiftCodeNotFound, msg=repr(result))
        db_session.expire_all()
        self.assertEqual(8, db_session.query(GiftCodeAttempt).filter_by(ip_address=self.stored_ip_address).count())

    def test_parallel_failed_attempts_cannot_exceed_the_member_limit(self) -> None:
        self.use_repeatable_read()
        other_ip = normalise_ip_address(f"2001:db8:{uuid4().hex[:4]}:{uuid4().hex[:4]}::1")
        for _ in range(MAX_FAILED_ATTEMPTS_PER_MEMBER - 1):
            db_session.add(GiftCodeAttempt(member_id=self.member.member_id, ip_address=other_ip, created_at=utc_now()))
        db_session.commit()
        self.addCleanup(self.delete_attempts, other_ip)
        find_gift_code = shop.gift_codes.find_gift_code
        # Read in this thread: an expired object of this thread's session must not be loaded from another thread.
        member_id = self.member.member_id
        ip_address = self.ip_address

        def slow_find(*args: Any, **kwargs: Any) -> Optional[GiftCode]:
            # Every request that gets this far has passed the limit. Waiting here lets all of them get there before
            # any of them has recorded its miss, if the limit is checked before the miss is recorded.
            time.sleep(0.5)
            return find_gift_code(*args, **kwargs)

        with patch("shop.gift_codes.find_gift_code", slow_find):
            results = self.run_in_threads(
                [lambda: lookup_gift_code(f"NOSUCH{uuid4().hex[:8].upper()}", member_id, ip_address) for _ in range(8)]
            )

        for result in results:
            self.assertIsInstance(result, (GiftCodeNotFound, GiftCodeRateLimited), msg=repr(result))
        answered = [result for result in results if isinstance(result, GiftCodeNotFound)]
        self.assertLessEqual(len(answered), 1)
        db_session.expire_all()
        self.assertLessEqual(
            db_session.query(GiftCodeAttempt).filter_by(member_id=self.member.member_id).count(),
            MAX_FAILED_ATTEMPTS_PER_MEMBER,
        )

    def delete_attempts(self, ip_address: str) -> None:
        db_session.execute(text("DELETE FROM webshop_gift_code_attempts WHERE ip_address = :ip"), {"ip": ip_address})
        db_session.commit()

    def use_repeatable_read(self) -> None:
        """
        Production reads with REPEATABLE READ, the system tests with READ COMMITTED. Sessions created from now on
        use REPEATABLE READ, until the test ends.
        """
        previous_engine = db_session.get_bind()
        engine = create_mysql_engine(**get_mysql_config(), isolation_level="REPEATABLE_READ")

        def restore() -> None:
            db_session_factory.init_with_engine(previous_engine)
            engine.dispose()

        self.addCleanup(restore)

    def test_the_same_member_redeeming_two_codes_at_the_same_moment_gets_both_extensions(self) -> None:
        self.use_repeatable_read()
        first = f"GIFT{uuid4().hex[:16].upper()}"
        second = f"GIFT{uuid4().hex[:16].upper()}"
        self.create_code(first)
        self.create_code(second)
        add_membership_days = shop.transactions.add_membership_days
        member_id = self.member.member_id
        ip_address = self.ip_address

        def slow_add_membership_days(*args: Any, **kwargs: Any) -> Any:
            # Both requests read the end of the member's current lab access here if nothing makes one wait for the other.
            time.sleep(0.5)
            return add_membership_days(*args, **kwargs)

        def redeem(code: str) -> GiftCode:
            # A request has read something, for example to log the member in, before it redeems. That read starts the
            # snapshot that REPEATABLE READ keeps for the rest of the transaction.
            db_session.query(Member).filter(Member.member_id == member_id).one()
            return redeem_gift_code(code, member_id, ip_address)

        with patch("shop.transactions.add_membership_days", slow_add_membership_days):
            results = self.run_in_threads([lambda code=code: redeem(code) for code in (first, second)])

        for result in results:
            self.assertIsInstance(result, GiftCode, msg=type(result).__name__)
        db_session.rollback()
        spans = (
            db_session.query(Span)
            .filter(Span.member_id == member_id, Span.type == Span.LABACCESS)
            .order_by(Span.startdate)
            .all()
        )
        self.assertEqual([60, 60], [(span.enddate - span.startdate).days for span in spans])
        self.assertEqual(spans[0].enddate, spans[1].startdate)

    def redeem_while_admin_edits_the_package(
        self, code: str, member_id: int, edit_sql: str, edit_args: dict
    ) -> Optional[int]:
        """
        Redeem the code with REPEATABLE READ, as production does. After the check and before the order is made, an
        admin edits the package's actions in another session, which gives up after a second. Returns the MySQL error
        number that the edit failed with, or None when the edit went through. The edit fails with the lock wait
        timeout when the redemption held the package until it was done. The connection of the edit keeps its short
        lock wait, and goes away when the test ends and the engine is disposed.
        """
        self.use_repeatable_read()
        add_transaction_to_db = shop.gift_codes.add_transaction_to_db
        ip_address = self.ip_address
        edit_errors: list[int] = []

        def edit_package() -> None:
            try:
                db_session.execute(text("SET SESSION innodb_lock_wait_timeout = 1"))
                db_session.execute(text(edit_sql), edit_args)
                db_session.commit()
            except DBAPIError as e:
                edit_errors.append(e.orig.args[0])
            finally:
                db_session.remove()

        def edit_then_add(*args: Any, **kwargs: Any) -> Any:
            admin = threading.Thread(target=edit_package)
            admin.start()
            admin.join(timeout=10)
            return add_transaction_to_db(*args, **kwargs)

        with patch("shop.gift_codes.add_transaction_to_db", edit_then_add):
            (result,) = self.run_in_threads([lambda: redeem_gift_code(code, member_id, ip_address)])
        self.assertIsInstance(result, (GiftCode, GiftCodeRefused), msg=type(result).__name__)
        return edit_errors[0] if edit_errors else None

    def test_an_admin_cannot_remove_a_package_action_between_the_check_and_the_order(self) -> None:
        self.db.create_product_action(
            product_id=self.product.id, action_type=ProductAction.ADD_MEMBERSHIP_DAYS, value=365
        )
        db_session.commit()
        code = f"GIFT{uuid4().hex[:16].upper()}"
        self.create_code(code)
        member = self.db.create_member(labaccess_agreement_at=utc_now())
        member_id = member.member_id
        product_id = self.product.id
        self.addCleanup(
            lambda: db_session.execute(
                text("UPDATE webshop_product_actions SET deleted_at = NULL WHERE product_id = :id"), {"id": product_id}
            )
        )

        # The package is eligible without a base membership because of its membership days. An admin removes them
        # after the check. Either the edit waits for the redemption, or the order sees the edit.
        edit_error = self.redeem_while_admin_edits_the_package(
            code,
            member_id,
            "UPDATE webshop_product_actions SET deleted_at = NOW() WHERE product_id = :product_id AND action_type = :action_type",
            {"product_id": product_id, "action_type": ProductAction.ADD_MEMBERSHIP_DAYS},
        )

        self.assertEqual(LOCK_WAIT_TIMEOUT, edit_error)
        db_session.rollback()
        span_types = {span.type for span in db_session.query(Span).filter(Span.member_id == member_id).all()}
        # Lab access on its own, for a member without a base membership, is what the check is there to prevent.
        self.assertNotEqual({Span.LABACCESS}, span_types)

    def test_an_admin_cannot_add_lab_access_to_an_empty_package_between_the_check_and_the_order(self) -> None:
        package = self.db.create_product(
            category_id=self.category.id, show=False, product_metadata={"gift_package": f"test-{uuid4()}"}
        )
        db_session.commit()
        package_id = package.id
        code = f"GIFT{uuid4().hex[:16].upper()}"
        self.create_code(code, product_id=package_id)
        member = self.db.create_member(labaccess_agreement_at=utc_now())
        member_id = member.member_id

        def clean_up() -> None:
            db_session.rollback()
            db_session.execute(text("DELETE FROM webshop_gift_codes WHERE product_id = :id"), {"id": package_id})
            db_session.execute(text("DELETE FROM webshop_product_actions WHERE product_id = :id"), {"id": package_id})
            self.db.delete_product(package_id)

        self.addCleanup(clean_up)

        # A package without lab access does not need a base membership. An admin adds lab access after the check, which
        # would give this member lab access on its own. The gap that the check read has to stop the insert.
        edit_error = self.redeem_while_admin_edits_the_package(
            code,
            member_id,
            "INSERT INTO webshop_product_actions (product_id, action_type, value) VALUES (:product_id, :action_type, 60)",
            {"product_id": package_id, "action_type": ProductAction.ADD_LABACCESS_DAYS},
        )

        self.assertEqual(LOCK_WAIT_TIMEOUT, edit_error)
        db_session.rollback()
        span_types = {span.type for span in db_session.query(Span).filter(Span.member_id == member_id).all()}
        self.assertNotEqual({Span.LABACCESS}, span_types)
