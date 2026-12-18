from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

from membership.models import Span
from service.db import db_session
from shop.gift_codes import (
    MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS,
    GiftCodeNotFound,
    GiftCodeRateLimited,
    GiftCodeRefusal,
    GiftCodeRefused,
    lookup_gift_code,
    redeem_gift_code,
    stockholm_today,
    utc_now,
)
from shop.models import GiftCode, GiftCodeAttempt, ProductAction, Transaction
from sqlalchemy import text
from test_aid.systest_base import SystestBase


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
        # A documentation address range, different for every test, so tests that run in parallel do not share limits.
        self.ip_address = f"2001:db8::{uuid4().hex[:4]}:{uuid4().hex[:4]}"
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
            text("DELETE FROM webshop_gift_code_attempts WHERE ip_address = :ip"), {"ip": self.ip_address}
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
        labaccess_end = (
            db_session.query(Span.enddate)
            .filter(Span.member_id == self.member.member_id, Span.type == Span.LABACCESS)
            .scalar()
        )
        self.assertEqual(stockholm_today() + timedelta(days=60), labaccess_end)

        with self.assertRaises(GiftCodeRefused) as raised:
            redeem_gift_code(code, self.member.member_id, self.ip_address)
        self.assertEqual(GiftCodeRefusal.redeemed, raised.exception.reason)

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
        db_session.add(GiftCodeAttempt(member_id=None, ip_address=self.ip_address, created_at=old))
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
                GiftCodeAttempt.ip_address == self.ip_address
            )
        ]
        self.assertEqual(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS, len(created))
        self.assertTrue(all(created_at > old for created_at in created))
