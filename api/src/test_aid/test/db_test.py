from unittest.mock import patch

import shop.models
from service.db import db_session
from shop.models import Product, ProductAction, ProductCategory, TransactionContent
from sqlalchemy.exc import IntegrityError, OperationalError

from test_aid.db import retry_on_deadlock
from test_aid.test_base import FlaskTestBase


def mysql_error(code: int, message: str) -> OperationalError:
    return OperationalError("INSERT INTO webshop_product_categories", {}, Exception(code, message))


def deadlock() -> OperationalError:
    return mysql_error(1213, "Deadlock found when trying to get lock; try restarting transaction")


class RetryOnDeadlockTest(FlaskTestBase):
    models = [shop.models]

    def setUp(self) -> None:
        sleep = patch("test_aid.db.sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def test_returns_the_result_without_retrying_when_there_is_no_error(self) -> None:
        calls = []

        def operation():
            calls.append(1)
            return "done"

        self.assertEqual(retry_on_deadlock(operation), "done")
        self.assertEqual(len(calls), 1)
        self.sleep.assert_not_called()

    def test_runs_again_after_a_deadlock(self) -> None:
        calls = []

        def operation():
            calls.append(1)
            if len(calls) < 3:
                raise deadlock()
            return len(calls)

        self.assertEqual(retry_on_deadlock(operation), 3)
        self.assertEqual(self.sleep.call_count, 2)

    def test_rolls_back_what_the_failed_attempt_did(self) -> None:
        calls = []

        def operation():
            calls.append(1)
            # The same display_order is unique, so a retry that did not discard the first attempt's row would fail.
            db_session.add(ProductCategory(name=f"category {len(calls)}", display_order=1))
            db_session.flush()
            if len(calls) == 1:
                raise deadlock()
            db_session.commit()

        retry_on_deadlock(operation)

        self.assertEqual([c.name for c in db_session.query(ProductCategory).all()], ["category 2"])

    def test_raises_the_deadlock_when_every_attempt_fails(self) -> None:
        calls = []

        def operation():
            calls.append(1)
            raise deadlock()

        with self.assertRaises(OperationalError):
            retry_on_deadlock(operation, attempts=3)
        self.assertEqual(len(calls), 3)

    def test_does_not_retry_other_mysql_errors(self) -> None:
        for code, message in [
            (1205, "Lock wait timeout exceeded"),
            (2013, "Lost connection"),
            (1062, "Duplicate entry"),
        ]:
            calls = []

            def operation():
                calls.append(1)
                raise mysql_error(code, message)

            with self.subTest(code=code):
                with self.assertRaises(OperationalError):
                    retry_on_deadlock(operation)
                self.assertEqual(len(calls), 1)

    def test_does_not_retry_exceptions_other_than_operational_error(self) -> None:
        calls = []

        def operation():
            calls.append(1)
            raise IntegrityError("INSERT", {}, Exception(1213, "not an operational error"))

        with self.assertRaises(IntegrityError):
            retry_on_deadlock(operation)
        self.assertEqual(len(calls), 1)

    def test_error_without_a_code_is_not_a_deadlock(self) -> None:
        calls = []

        def operation():
            calls.append(1)
            raise OperationalError("SELECT 1", {}, Exception())

        with self.assertRaises(OperationalError):
            retry_on_deadlock(operation)
        self.assertEqual(len(calls), 1)


class DeleteShopDataTest(FlaskTestBase):
    models = [shop.models]

    def test_deleted_product_and_category_are_marked_deleted_and_keep_their_rows(self) -> None:
        category = self.db.create_category()
        product = self.db.create_product()
        action = self.db.create_product_action(action_type=ProductAction.ADD_MEMBERSHIP_DAYS, value=365)
        transaction = self.db.create_transaction()
        self.db.create_transaction_content(transaction_id=transaction.id, product_id=product.id)
        category_id, product_id, action_id = category.id, product.id, action.id

        self.db.delete_product(product_id)
        self.db.delete_category(category_id)

        db_session.expire_all()
        self.assertIsNotNone(db_session.get(Product, product_id).deleted_at)
        self.assertIsNotNone(db_session.get(ProductCategory, category_id).deleted_at)
        self.assertIsNotNone(db_session.get(ProductAction, action_id))
        self.assertEqual(db_session.query(TransactionContent).filter_by(product_id=product_id).count(), 1)

    def test_delete_only_touches_the_given_product(self) -> None:
        self.db.create_category()
        first = self.db.create_product()
        first_id = first.id
        second = self.db.create_product()
        second_id = second.id

        self.db.delete_product(first_id)

        db_session.expire_all()
        self.assertIsNotNone(db_session.get(Product, first_id).deleted_at)
        self.assertIsNone(db_session.get(Product, second_id).deleted_at)
