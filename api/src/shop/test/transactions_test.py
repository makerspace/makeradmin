from decimal import Decimal
from unittest.mock import patch

import membership.models
import shop.models
from basic_types.enums import PriceLevel
from service.db import db_session
from service.error import BadRequest, NotFound
from shop.transactions import CartItem, Purchase, create_transaction, get_source_transaction
from test_aid.test_base import FlaskTestBase


class ShopDataTest(FlaskTestBase):
    models = [membership.models, shop.models]

    def test_finds_transaction_for_stripe_pending(self) -> None:
        member = self.db.create_member()
        transaction = self.db.create_transaction(
            member_id=member.member_id,
            amount=Decimal("50"),
            status=shop.models.Transaction.Status.pending,
        )
        pending = shop.models.StripePending(
            transaction_id=transaction.id,
            stripe_token="stripe_token",
        )
        db_session.add(pending)
        db_session.commit()

        found_transaction = get_source_transaction("stripe_token")
        self.assertIsNotNone(found_transaction)
        self.assertEqual(transaction.id, found_transaction.id)


class GiftPackagePurchaseTest(FlaskTestBase):
    models = [membership.models, shop.models]

    def create_purchase(self, **product_kwargs) -> tuple[Purchase, shop.models.Product]:
        self.db.create_category()
        product = self.db.create_product(price=Decimal("700"), **product_kwargs)
        db_session.commit()
        purchase = Purchase(
            cart=[CartItem(product.id, 1)],
            expected_sum=str(product.price),
            stripe_payment_method_id="not_used",
        )
        return purchase, product

    def test_gift_package_cannot_be_purchased(self) -> None:
        member = self.db.create_member()
        purchase, _ = self.create_purchase(show=False, product_metadata={"gift_package": "access_2_months"})

        with self.assertRaises(BadRequest):
            create_transaction(member_id=member.member_id, purchase=purchase)

        self.assertEqual(0, db_session.query(shop.models.Transaction).count())

    def test_gift_package_in_cart_with_other_product_refuses_whole_cart(self) -> None:
        member = self.db.create_member()
        purchase, _ = self.create_purchase(product_metadata={"gift_package": "starter_3_months"})
        other = self.db.create_product(price=Decimal("50"))
        db_session.commit()
        purchase.cart.insert(0, CartItem(other.id, 1))
        purchase.expected_sum = str(Decimal("750"))

        with self.assertRaises(BadRequest):
            create_transaction(member_id=member.member_id, purchase=purchase)

        self.assertEqual(0, db_session.query(shop.models.Transaction).count())

    def test_gift_package_with_null_value_cannot_be_purchased(self) -> None:
        member = self.db.create_member()
        purchase, _ = self.create_purchase(show=False, product_metadata={"gift_package": None})

        with self.assertRaises(BadRequest):
            create_transaction(member_id=member.member_id, purchase=purchase)

        self.assertEqual(0, db_session.query(shop.models.Transaction).count())

    def test_gift_package_after_other_product_is_refused_before_any_stripe_call(self) -> None:
        member = self.db.create_member(price_level=PriceLevel.LowIncomeDiscount.value)
        purchase, _ = self.create_purchase(product_metadata={"gift_package": "access_1_month"})
        discounted = self.db.create_product(
            price=Decimal("50"), product_metadata={"allowed_price_levels": [PriceLevel.LowIncomeDiscount.value]}
        )
        db_session.commit()
        purchase.cart.insert(0, CartItem(discounted.id, 1))

        # An empty discount cache makes the discount lookup of the first product ask Stripe for coupons.
        with (
            patch.dict("shop.stripe_discounts.DISCOUNT_FRACTIONS", {level: None for level in PriceLevel}),
            patch("shop.stripe_discounts.stripe.Coupon.list") as coupon_list,
        ):
            with self.assertRaises(BadRequest):
                create_transaction(member_id=member.member_id, purchase=purchase)

        coupon_list.assert_not_called()
        self.assertEqual(0, db_session.query(shop.models.Transaction).count())

    def test_gift_package_after_unknown_product_is_refused(self) -> None:
        member = self.db.create_member()
        purchase, product = self.create_purchase(product_metadata={"gift_package": "access_1_month"})
        purchase.cart.insert(0, CartItem(product.id + 1000, 1))

        with self.assertRaises(BadRequest):
            create_transaction(member_id=member.member_id, purchase=purchase)

        self.assertEqual(0, db_session.query(shop.models.Transaction).count())

    def test_unknown_product_is_not_found(self) -> None:
        member = self.db.create_member()
        purchase, product = self.create_purchase()
        purchase.cart[0] = CartItem(product.id + 1000, 1)

        with self.assertRaises(NotFound):
            create_transaction(member_id=member.member_id, purchase=purchase)

    def test_hidden_product_that_is_not_a_gift_package_can_be_purchased(self) -> None:
        member = self.db.create_member()
        purchase, product = self.create_purchase(show=False, product_metadata={"allowed_price_levels": []})

        transaction = create_transaction(member_id=member.member_id, purchase=purchase)

        self.assertEqual(Decimal("700"), transaction.amount)
        self.assertEqual([product.id], [content.product_id for content in transaction.contents])
