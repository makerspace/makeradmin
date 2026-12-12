from service.db import db_session
from shop.models import Transaction
from test_aid.systest_base import ApiTest


class GiftProductTest(ApiTest):
    @classmethod
    def setUpClass(self) -> None:
        super().setUpClass()
        self.db.create_category()
        self.product = self.db.create_product()
        db_session.commit()

    def test_gift_product_creates_a_completed_zero_amount_transaction_per_member(self) -> None:
        members = [self.api.create_member(), self.api.create_member()]
        member_ids = [m["member_id"] for m in members]

        transaction_ids = (
            self.post(
                "/webshop/gift-product",
                {"product_id": self.product.id, "count": 3, "member_ids": member_ids},
            )
            .expect(code=200, status="ok")
            .data["transaction_ids"]
        )

        self.assertEqual(2, len(transaction_ids))
        transactions = db_session.query(Transaction).filter(Transaction.id.in_(transaction_ids)).all()
        self.assertCountEqual(member_ids, [t.member_id for t in transactions])
        self.assertEqual({0}, {t.amount for t in transactions})
        self.assertEqual({Transaction.Status.completed}, {t.status for t in transactions})

    def test_gift_product_rejects_unknown_product(self) -> None:
        member = self.api.create_member()
        self.post(
            "/webshop/gift-product",
            {"product_id": 999999999, "count": 1, "member_ids": [member["member_id"]]},
        ).expect(code=400)

    def test_removed_gift_card_routes_return_404(self) -> None:
        self.get("/webshop/gift-card").expect(code=404)
