from threading import Barrier, Thread
from uuid import uuid4

from service.db import db_session
from shop.models import Product, ProductCategory, TransactionContent
from sqlalchemy import update
from test_aid.db import retry_on_deadlock
from test_aid.systest_base import SystestBase


class RetryOnDeadlockMysqlTest(SystestBase):
    """Runs against MySQL: the unit tests use SQLite, which never reports a deadlock."""

    def test_two_transactions_updating_rows_in_opposite_order_both_succeed(self) -> None:
        ids = [int(self.db.create_category(name=f"category-{uuid4()}").id) for _ in range(2)]
        self.addCleanup(lambda: [self.db.delete_category(id) for id in ids])

        both_hold_one_lock = Barrier(2, timeout=20)
        attempts: dict[str, int] = {"a": 0, "b": 0}
        errors: list[BaseException] = []

        def rename(thread_name: str, own_id: int, other_id: int) -> None:
            def operation() -> None:
                attempts[thread_name] += 1
                db_session.execute(update(ProductCategory).where(ProductCategory.id == own_id).values(name=thread_name))
                if attempts[thread_name] == 1:
                    # Both transactions now hold one row and ask for the other one: MySQL aborts one of them.
                    both_hold_one_lock.wait()
                db_session.execute(
                    update(ProductCategory).where(ProductCategory.id == other_id).values(name=thread_name)
                )
                db_session.commit()

            try:
                retry_on_deadlock(operation)
            except BaseException as e:
                errors.append(e)
                both_hold_one_lock.abort()
            finally:
                db_session.remove()

        threads = [
            Thread(target=rename, args=("a", ids[0], ids[1])),
            Thread(target=rename, args=("b", ids[1], ids[0])),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertEqual(errors, [])
        # Exactly one of the two was chosen as the deadlock victim and ran again.
        self.assertEqual(sorted(attempts.values()), [1, 2])
        db_session.expire_all()
        names = {c.name for c in db_session.query(ProductCategory).filter(ProductCategory.id.in_(ids))}
        self.assertEqual(len(names), 1)


class DeleteShopDataMysqlTest(SystestBase):
    def test_deleting_a_product_that_has_been_purchased_works(self) -> None:
        category = self.db.create_category(name=f"category-{uuid4()}")
        product = self.db.create_product(name=f"product-{uuid4()}")
        db_session.commit()
        category_id, product_id = int(category.id), int(product.id)
        transaction = self.db.create_transaction()
        self.db.create_transaction_content(transaction_id=transaction.id, product_id=product_id)

        self.db.delete_product(product_id)
        self.db.delete_category(category_id)

        db_session.expire_all()
        self.assertIsNotNone(db_session.get(Product, product_id).deleted_at)
        self.assertIsNotNone(db_session.get(ProductCategory, category_id).deleted_at)
        self.assertEqual(db_session.query(TransactionContent).filter_by(product_id=product_id).count(), 1)
