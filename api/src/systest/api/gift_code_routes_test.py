import json
import logging
import threading
from datetime import timedelta
from decimal import Decimal
from typing import Any, Callable, Optional
from unittest.mock import mock_open, patch
from uuid import uuid4

import shop
import shop.views
from core.auth import generate_token
from core.models import AccessToken
from flask import Flask
from i18n.locales import translate
from membership.models import Member, Span
from messages.models import Message
from service.db import db_session, db_session_factory
from service.error import ApiError, error_handler_api
from service.traffic_logger import traffic_logger_commit, traffic_logger_init
from shop.gift_codes import (
    MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS,
    MAX_FAILED_ATTEMPTS_PER_MEMBER,
    normalise_ip_address,
    stockholm_today,
    utc_now,
)
from shop.models import GiftCode, GiftCodeAttempt, ProductAction, Transaction, TransactionAction, TransactionContent
from sqlalchemy import delete, text, update
from test_aid.systest_base import ApiTest

LOOKUP = "/webshop/gift_code/lookup"
REDEEM = "/webshop/member/current/gift_code/redeem"

TEST_ADDRESS = object()  # Stands for the address of the test, as the forwarded_for argument of a request.


def documentation_address() -> str:
    """An IPv6 address in the documentation range, in a /64 network no other test and no real client has."""
    unique = uuid4().hex
    return f"2001:db8:{unique[:4]}:{unique[4:8]}::1"


class GiftCodeRoutesBase(ApiTest):
    """
    Base for tests of the gift code routes. The data is made directly in the database, because the routes are what is
    tested. Members get an access token made in the database too, so that they can call the member routes.

    Every request to the api carries an X-Forwarded-For header with an address of the test's own, as the proxy would
    add it, so the attempts the api records for the test are the only ones at that address. A request that should reach
    the api without the header says `forwarded_for=None`.
    """

    def setUp(self) -> None:
        super().setUp()
        self.client_address = documentation_address()
        self.add_forwarded_for_to_requests()
        self.category = self.db.create_category()
        self.product = self.db.create_product(
            category_id=self.category.id, show=False, product_metadata={"gift_package": f"test-{uuid4()}"}
        )
        self.db.create_product_action(
            product_id=self.product.id, action_type=ProductAction.ADD_LABACCESS_DAYS, value=60
        )
        db_session.commit()
        self.member_ids: list[int] = []
        self.member = self.create_member()
        self.token = self.login(self.member)

    def tearDown(self) -> None:
        db_session.rollback()
        product_ids = [self.product.id] + getattr(self, "extra_product_ids", [])
        for product_id in product_ids:
            db_session.execute(text("DELETE FROM webshop_gift_codes WHERE product_id = :id"), {"id": product_id})
        for member_id in self.member_ids:
            db_session.execute(text("DELETE FROM access_tokens WHERE user_id = :id"), {"id": member_id})
            self.delete_attempts_where("member_id = :id", id=member_id)
        self.delete_attempts_where("ip_address = :ip", ip=normalise_ip_address(self.client_address))
        for product_id in product_ids:
            self.db.delete_product(product_id)
        self.db.delete_category(self.category.id)
        db_session.commit()
        super().tearDown()

    def add_forwarded_for_to_requests(self) -> None:
        """
        Wrap the request method of the api factory, which the whole test class shares, for this test only. The factory
        is put back as it was when the test ends, so that a later test does not wrap the wrapper of an earlier one.
        """
        factory = self.api
        had_own_request = "request" in vars(factory)
        send = factory.request

        def send_with_address(method: str, path: str, forwarded_for: Any = TEST_ADDRESS, **kwargs: Any) -> Any:
            if forwarded_for is TEST_ADDRESS:
                forwarded_for = self.client_address
            sets_header = "headers" in kwargs and any(name.lower() == "x-forwarded-for" for name in kwargs["headers"])
            if forwarded_for is not None and not sets_header:
                if "headers" not in kwargs:
                    kwargs["headers"] = {"Authorization": "Bearer " + kwargs.pop("token", factory.api_token)}
                kwargs["headers"] = {**kwargs["headers"], "X-Forwarded-For": forwarded_for}
            return send(method, path, **kwargs)

        def restore() -> None:
            if had_own_request:
                factory.request = send  # type: ignore[method-assign]
            else:
                del factory.request

        factory.request = send_with_address  # type: ignore[method-assign]
        self.addCleanup(restore)

    def attempt_ids(self, where: str, **params: Any) -> list[int]:
        return [
            attempt_id
            for (attempt_id,) in db_session.execute(
                text(f"SELECT id FROM webshop_gift_code_attempts WHERE {where}"), params
            )
        ]

    def delete_attempts_where(self, where: str, **params: Any) -> None:
        """
        Delete attempts by their ids. A delete by range locks the whole range, and it can deadlock with the api, which
        records and deletes attempts for the tests that run at the same time.
        """
        ids = self.attempt_ids(where, **params)
        if ids:
            db_session.execute(delete(GiftCodeAttempt).where(GiftCodeAttempt.id.in_(ids)))
        db_session.commit()

    def create_member(self, base_membership: bool = True, **kwargs: Any) -> Member:
        kwargs.setdefault("labaccess_agreement_at", utc_now())
        member = self.db.create_member(**kwargs)
        if base_membership:
            self.db.create_span(
                member=member,
                type=Span.MEMBERSHIP,
                startdate=stockholm_today() - timedelta(days=10),
                enddate=stockholm_today() + timedelta(days=300),
            )
        self.member_ids.append(member.member_id)
        return member

    def login(self, member: Member) -> str:
        token = generate_token()
        db_session.add(
            AccessToken(
                user_id=member.member_id,
                access_token=token,
                browser="systest",
                ip="",
                expires=utc_now() + timedelta(hours=1),
                lifetime=3600,
            )
        )
        db_session.commit()
        return token

    def create_code(self, **kwargs: Any) -> str:
        code = f"GIFT{uuid4().hex[:16].upper()}"
        values: dict[str, Any] = dict(
            code=code,
            product_id=self.product.id,
            source=GiftCode.Source.admin,
            valid_until=stockholm_today(),
            price_paid=Decimal("0"),
        )
        values.update(kwargs)
        db_session.add(GiftCode(**values))
        db_session.commit()
        return code

    def create_starter_package(self) -> int:
        product = self.db.create_product(
            category_id=self.category.id, show=False, product_metadata={"gift_package": f"test-{uuid4()}"}
        )
        self.db.create_product_action(product_id=product.id, action_type=ProductAction.ADD_LABACCESS_DAYS, value=60)
        self.db.create_product_action(product_id=product.id, action_type=ProductAction.ADD_MEMBERSHIP_DAYS, value=365)
        db_session.commit()
        self.extra_product_ids = getattr(self, "extra_product_ids", []) + [product.id]
        return product.id

    def soft_delete(self, member: Member) -> None:
        db_session.execute(update(Member).where(Member.member_id == member.member_id).values(deleted_at=utc_now()))
        db_session.commit()

    def typed(self, code: str) -> str:
        """The code the way a person types it: lower case, with hyphens and spaces."""
        return f" {code[:4].lower()}-{code[4:8]} {code[8:12]}-{code[12:]} "

    def status_of(self, code: str) -> GiftCode.Status:
        db_session.rollback()
        return db_session.query(GiftCode.status).filter(GiftCode.code == code).scalar()

    def lookup(self, code: str, token: Optional[str] = None) -> Any:
        """Look up with a member's token, or without login when there is no token."""
        if token is None:
            return self.post(LOOKUP, {"code": code}, headers={})
        return self.post(LOOKUP, {"code": code}, token=token)

    def redeem(self, code: str, token: Optional[str] = None) -> Any:
        return self.post(REDEEM, {"code": code}, token=token or self.token)

    def assert_no_code_in_response(self, response: Any, *codes: str) -> None:
        for code in codes:
            self.assertNotIn(code, response.response.text)
            self.assertNotIn(code, response.response.url)


class GiftCodeRoutesLookupTest(GiftCodeRoutesBase):
    def test_lookup_without_login_gives_the_package_and_that_it_can_be_redeemed(self) -> None:
        code = self.create_code()

        response = self.lookup(self.typed(code)).expect(200, status="ok")

        self.assertEqual(
            {
                "package": {
                    "product_id": self.product.id,
                    "name": self.product.name,
                    "gives": [{"action": "add_labaccess_days", "value": 60}],
                },
                "can_redeem": True,
                "reason": None,
            },
            response.data,
        )

    def test_lookup_changes_nothing(self) -> None:
        code = self.create_code()
        orders_before = db_session.query(Transaction).filter(Transaction.member_id == self.member.member_id).count()

        self.lookup(code).expect(200)
        self.lookup(code, self.token).expect(200)

        self.assertEqual(GiftCode.Status.active, self.status_of(code))
        self.assertEqual(
            orders_before, db_session.query(Transaction).filter(Transaction.member_id == self.member.member_id).count()
        )

    def test_lookup_does_not_tell_who_bought_or_got_the_code(self) -> None:
        code = self.create_code(
            buyer_name="Bertil Buyer",
            buyer_email="bertil.buyer@example.com",
            giver_name="Gunnar Giver",
            receiver_name="Rakel Receiver",
            note="Happy birthday from the whole family",
            stripe_payment_id="pi_secret_payment",
            price_paid=Decimal("1234.00"),
        )

        for response in (self.lookup(code), self.lookup(code, self.token)):
            response.expect(200)
            text_of_response = response.response.text
            for private in (
                "Bertil",
                "buyer",
                "bertil.buyer@example.com",
                "Gunnar",
                "Rakel",
                "birthday",
                "pi_secret_payment",
                "1234",
                "price_paid",
            ):
                self.assertNotIn(private, text_of_response)
            self.assertEqual({"package", "can_redeem", "reason"}, set(response.data))

    def test_lookup_with_login_checks_the_base_membership(self) -> None:
        code = self.create_code()
        without_membership = self.create_member(base_membership=False)
        token_without_membership = self.login(without_membership)

        self.lookup(code, self.token).expect(200, data__can_redeem=True, data__reason=None)
        self.lookup(code, token_without_membership).expect(
            200, data__can_redeem=False, data__reason="base_membership_required"
        )
        # Without login the member is not known, so the base membership is not checked.
        self.lookup(code).expect(200, data__can_redeem=True, data__reason=None)

    def test_lookup_by_a_member_deleted_after_login_is_answered_like_a_visitor(self) -> None:
        code = self.create_code()
        without_membership = self.create_member(base_membership=False)
        token = self.login(without_membership)
        self.lookup(code, token).expect(200, data__can_redeem=False, data__reason="base_membership_required")
        self.soft_delete(without_membership)

        self.lookup(code, token).expect(200, data__can_redeem=True, data__reason=None)

    def test_starter_package_can_be_looked_up_by_a_member_without_base_membership(self) -> None:
        product_id = self.create_starter_package()
        code = self.create_code(product_id=product_id)
        without_membership = self.create_member(base_membership=False)

        response = self.lookup(code, self.login(without_membership)).expect(200)

        self.assertTrue(response.data["can_redeem"])
        self.assertEqual(
            [
                {"action": "add_labaccess_days", "value": 60},
                {"action": "add_membership_days", "value": 365},
            ],
            response.data["package"]["gives"],
        )

    def test_a_removed_action_is_not_listed(self) -> None:
        product_id = self.create_starter_package()
        code = self.create_code(product_id=product_id)
        db_session.execute(
            text(
                "UPDATE webshop_product_actions SET deleted_at = NOW()"
                " WHERE product_id = :id AND action_type = 'add_membership_days'"
            ),
            {"id": product_id},
        )
        db_session.commit()

        response = self.lookup(code).expect(200)

        self.assertEqual([{"action": "add_labaccess_days", "value": 60}], response.data["package"]["gives"])

    def test_redeemed_cancelled_and_expired_codes_are_told_apart(self) -> None:
        cases = {
            "redeemed": dict(status=GiftCode.Status.redeemed),
            "cancelled": dict(status=GiftCode.Status.cancelled),
            "expired": dict(valid_until=stockholm_today() - timedelta(days=1)),
        }
        for reason, values in cases.items():
            with self.subTest(reason=reason):
                code = self.create_code(**values)

                for response in (self.lookup(code), self.lookup(code, self.token)):
                    response.expect(200, data__can_redeem=False, data__reason=reason)
                    self.assertEqual(self.product.id, response.data["package"]["product_id"])

    def test_the_last_valid_day_can_be_redeemed(self) -> None:
        code = self.create_code(valid_until=stockholm_today())

        self.lookup(code).expect(200, data__can_redeem=True)

    def test_unknown_code_is_not_found_with_a_message_and_a_reason(self) -> None:
        for token in (None, self.token):
            unknown = f"NOSUCH{uuid4().hex[:16].upper()}"
            response = self.lookup(unknown, token).expect(404, status="error", what="not_found")

            self.assertEqual(translate("gift_codes:refusal.not_found"), response.get("message"))
            self.assert_no_code_in_response(response, unknown)

    def test_code_is_matched_in_any_case_with_spaces_and_hyphens(self) -> None:
        code = self.create_code()

        for typed in (code, code.lower(), self.typed(code), f"{code[:6]}–{code[6:]}"):
            with self.subTest(typed=typed):
                self.lookup(typed).expect(200, data__can_redeem=True)

    def test_strange_input_is_not_found_and_does_not_fail(self) -> None:
        for typed in ("GIFTÅÄÖ", "A" * 33, "A" * 5000, "😀", "'; DROP TABLE webshop_gift_codes; --", "ſ" * 8):
            with self.subTest(typed=typed[:10]):
                self.lookup(typed).expect(404, what="not_found")

    def test_missing_or_wrong_body_is_a_bad_request_and_not_an_attempt(self) -> None:
        attempts_before = (
            db_session.query(GiftCodeAttempt).filter(GiftCodeAttempt.member_id == self.member.member_id).count()
        )

        for body in (
            {},
            {"code": None},
            {"code": ""},
            {"code": "   "},
            {"code": 12345},
            {"code": ["A"]},
            {"kode": "A"},
        ):
            with self.subTest(body=body):
                self.post(LOOKUP, body, token=self.token).expect(
                    400, what="required", fields="code", message=translate("gift_codes:refusal.required")
                )
        self.post(LOOKUP, None, token=self.token).expect(400, what="required")
        self.request("post", LOOKUP, data="not json", token=self.token).expect(400, what="required")

        db_session.rollback()
        self.assertEqual(
            attempts_before,
            db_session.query(GiftCodeAttempt).filter(GiftCodeAttempt.member_id == self.member.member_id).count(),
        )

    def test_code_in_the_url_is_ignored(self) -> None:
        code = self.create_code()

        for path in (f"{LOOKUP}?code={code}", f"{LOOKUP}/{code}"):
            with self.subTest(path=path.replace(code, "CODE")):
                response = self.request("post", path, headers={})
                self.assertIn(response.response.status_code, (400, 404))
        self.request("post", f"{REDEEM}?code={code}", token=self.token).expect(400, what="required")
        self.request("get", f"{LOOKUP}?code={code}", headers={}).expect(405)

        self.assertEqual(GiftCode.Status.active, self.status_of(code))

    def test_invalid_login_token_is_looked_up_without_login(self) -> None:
        code = self.create_code()

        self.lookup(code, "this-is-not-a-token").expect(200, data__can_redeem=True)

    def test_a_service_token_is_looked_up_without_a_member(self) -> None:
        code = self.create_code()

        self.request("post", LOOKUP, json={"code": code}).expect(200, data__can_redeem=True)

    def test_lookup_by_a_member_counts_misses_for_the_member(self) -> None:
        self.lookup(f"NOSUCH{uuid4().hex[:16].upper()}", self.token).expect(404)

        db_session.rollback()
        self.assertEqual(
            1, db_session.query(GiftCodeAttempt).filter(GiftCodeAttempt.member_id == self.member.member_id).count()
        )


class GiftCodeRoutesRedeemTest(GiftCodeRoutesBase):
    def test_redeem_gives_access_through_a_completed_zero_kr_order(self) -> None:
        code = self.create_code()
        current_end = utc_now().date() + timedelta(days=20)
        self.db.create_span(
            member=self.member,
            type=Span.LABACCESS,
            startdate=utc_now().date() - timedelta(days=10),
            enddate=current_end,
        )

        response = self.redeem(self.typed(code)).expect(200, status="ok")

        db_session.rollback()
        gift_code = db_session.query(GiftCode).filter(GiftCode.code == code).one()
        self.assertEqual(GiftCode.Status.redeemed, gift_code.status)
        self.assertEqual(self.member.member_id, gift_code.redeemed_by_member_id)
        self.assertLess(utc_now() - gift_code.redeemed_at, timedelta(minutes=1))
        transaction = db_session.get(Transaction, gift_code.redeemed_transaction_id)
        self.assertEqual(
            {
                "package": {
                    "product_id": self.product.id,
                    "name": self.product.name,
                    "gives": [{"action": "add_labaccess_days", "value": 60}],
                },
                "transaction_id": transaction.id,
            },
            response.data,
        )
        self.assertEqual(self.member.member_id, transaction.member_id)
        self.assertEqual(Transaction.Status.completed, transaction.status)
        self.assertEqual(Decimal("0.00"), transaction.amount)
        content = db_session.query(TransactionContent).filter(TransactionContent.transaction_id == transaction.id).one()
        self.assertEqual((self.product.id, 1, Decimal("0.00")), (content.product_id, content.count, content.amount))

        spans = (
            db_session.query(Span)
            .filter(Span.member_id == self.member.member_id, Span.type == Span.LABACCESS)
            .order_by(Span.enddate)
            .all()
        )
        self.assertEqual(2, len(spans))
        self.assertEqual(current_end, spans[1].startdate)
        self.assertEqual(current_end + timedelta(days=60), spans[1].enddate)

        messages = db_session.query(Message).filter(Message.member_id == self.member.member_id).all()
        self.assertEqual(
            ["add_labaccess_time", "receipt"], sorted(message.template for message in messages if message.template)
        )
        for message in messages:
            self.assertEqual(self.member.email, message.recipient)
            self.assertEqual(Message.QUEUED, message.status)
            self.assertNotIn(code, message.subject + message.body)

        receipt = self.get(f"/webshop/member/current/receipt/{transaction.id}", token=self.token).expect(200)
        self.assertEqual(transaction.id, receipt.data["transaction"]["id"])

    def test_redeem_does_not_tell_who_bought_the_code(self) -> None:
        code = self.create_code(buyer_name="Bertil Buyer", buyer_email="bertil.buyer@example.com", note="Hej hopp")

        response = self.redeem(code).expect(200)

        for private in ("Bertil", "bertil.buyer@example.com", "Hej hopp"):
            self.assertNotIn(private, response.response.text)

    def test_a_starter_package_gives_membership_and_access_to_a_member_without_base_membership(self) -> None:
        code = self.create_code(product_id=self.create_starter_package())
        member = self.create_member(base_membership=False)

        self.redeem(code, self.login(member)).expect(200)

        db_session.rollback()
        spans = {span.type: span for span in db_session.query(Span).filter(Span.member_id == member.member_id).all()}
        self.assertEqual({Span.MEMBERSHIP, Span.LABACCESS}, set(spans))
        self.assertEqual(365, (spans[Span.MEMBERSHIP].enddate - spans[Span.MEMBERSHIP].startdate).days)
        self.assertEqual(60, (spans[Span.LABACCESS].enddate - spans[Span.LABACCESS].startdate).days)

    def test_lab_access_waits_for_the_signed_agreement(self) -> None:
        code = self.create_code()
        member = self.create_member(labaccess_agreement_at=None)

        self.redeem(code, self.login(member)).expect(200)

        db_session.rollback()
        self.assertEqual(
            0, db_session.query(Span).filter(Span.member_id == member.member_id, Span.type == Span.LABACCESS).count()
        )
        pending = (
            db_session.query(TransactionAction)
            .join(TransactionContent, TransactionAction.content_id == TransactionContent.id)
            .join(Transaction, TransactionContent.transaction_id == Transaction.id)
            .filter(Transaction.member_id == member.member_id)
            .one()
        )
        self.assertEqual(TransactionAction.Status.pending, pending.status)
        self.assertEqual(GiftCode.Status.redeemed, self.status_of(code))

    def test_a_second_redeem_of_the_same_code_is_refused_and_creates_nothing(self) -> None:
        code = self.create_code()
        other = self.create_member()
        self.redeem(code).expect(200)
        member_ids = [self.member.member_id, other.member_id]

        def orders() -> int:
            db_session.rollback()
            return db_session.query(Transaction).filter(Transaction.member_id.in_(member_ids)).count()

        orders_before = orders()

        self.redeem(code).expect(422, status="error", what="redeemed")
        self.redeem(code, self.login(other)).expect(422, what="redeemed")

        self.assertEqual(orders_before, orders())
        self.assertEqual(
            self.member.member_id,
            db_session.query(GiftCode.redeemed_by_member_id).filter(GiftCode.code == code).scalar(),
        )

    def test_a_member_deleted_after_login_cannot_redeem_and_the_code_stays_active(self) -> None:
        code = self.create_code()
        member_id = self.member.member_id

        def state() -> tuple[int, int, int]:
            db_session.rollback()
            return (
                db_session.query(Transaction).filter(Transaction.member_id == member_id).count(),
                db_session.query(Span).filter(Span.member_id == member_id, Span.deleted_at.is_(None)).count(),
                db_session.query(GiftCodeAttempt).filter(GiftCodeAttempt.member_id == member_id).count(),
            )

        before = state()
        self.soft_delete(self.member)

        self.redeem(code).expect(404, status="error")

        self.assertEqual(before, state())
        self.assertEqual(GiftCode.Status.active, self.status_of(code))
        db_session.execute(update(Member).where(Member.member_id == member_id).values(deleted_at=None))
        db_session.commit()
        self.redeem(code).expect(200)
        self.assertEqual(GiftCode.Status.redeemed, self.status_of(code))

    def test_a_member_who_is_signing_up_redeems_a_starter_code_and_is_activated(self) -> None:
        # register() creates the member with deleted_at and pending_activation set, and logs them in.
        code = self.create_code(product_id=self.create_starter_package())
        signing_up = self.create_member(base_membership=False)
        token = self.login(signing_up)
        db_session.execute(
            update(Member)
            .where(Member.member_id == signing_up.member_id)
            .values(deleted_at=utc_now(), pending_activation=True)
        )
        db_session.commit()

        self.redeem(code, token).expect(200, status="ok")

        db_session.rollback()
        deleted_at, pending_activation = (
            db_session.query(Member.deleted_at, Member.pending_activation)
            .filter(Member.member_id == signing_up.member_id)
            .one()
        )
        self.assertIsNone(deleted_at)
        self.assertFalse(pending_activation)
        self.assertEqual(GiftCode.Status.redeemed, self.status_of(code))
        self.assertEqual(
            signing_up.member_id,
            db_session.query(GiftCode.redeemed_by_member_id).filter(GiftCode.code == code).scalar(),
        )

    def test_each_refusal_has_its_own_status_reason_and_message(self) -> None:
        without_membership = self.create_member(base_membership=False)
        token_without_membership = self.login(without_membership)
        cases: dict[str, tuple[dict[str, Any], str, int]] = {
            "redeemed": (dict(status=GiftCode.Status.redeemed), self.token, 422),
            "cancelled": (dict(status=GiftCode.Status.cancelled), self.token, 422),
            "expired": (dict(valid_until=stockholm_today() - timedelta(days=1)), self.token, 422),
            "base_membership_required": ({}, token_without_membership, 422),
        }
        for reason, (values, token, status) in cases.items():
            with self.subTest(reason=reason):
                code = self.create_code(**values)

                response = self.redeem(code, token).expect(status, status="error", what=reason)

                self.assertEqual(translate(f"gift_codes:refusal.{reason}"), response.get("message"))
                self.assert_no_code_in_response(response, code)
                self.assertEqual(values.get("status", GiftCode.Status.active), self.status_of(code))

        self.assertEqual(
            0, db_session.query(Transaction).filter(Transaction.member_id == without_membership.member_id).count()
        )

    def test_unknown_code_is_not_found_and_counts_as_an_attempt(self) -> None:
        unknown = f"NOSUCH{uuid4().hex[:16].upper()}"

        response = self.redeem(unknown).expect(404, status="error", what="not_found")

        self.assertEqual(translate("gift_codes:refusal.not_found"), response.get("message"))
        self.assert_no_code_in_response(response, unknown)
        db_session.rollback()
        self.assertEqual(
            1, db_session.query(GiftCodeAttempt).filter(GiftCodeAttempt.member_id == self.member.member_id).count()
        )

    def test_refused_codes_that_exist_do_not_count_as_attempts(self) -> None:
        code = self.create_code(status=GiftCode.Status.cancelled)

        for _ in range(MAX_FAILED_ATTEMPTS_PER_MEMBER + 2):
            self.redeem(code).expect(422, what="cancelled")

        db_session.rollback()
        self.assertEqual(
            0, db_session.query(GiftCodeAttempt).filter(GiftCodeAttempt.member_id == self.member.member_id).count()
        )

    def test_redeem_needs_a_logged_in_member(self) -> None:
        code = self.create_code()

        self.request("post", REDEEM, json={"code": code}, headers={}).expect(403)
        self.request("post", REDEEM, json={"code": code}).expect(403)
        self.post(REDEEM, {"code": code}, token="this-is-not-a-token").expect(401)

        self.assertEqual(GiftCode.Status.active, self.status_of(code))

    def test_redeem_with_bad_bodies_is_a_bad_request_and_keeps_the_code(self) -> None:
        code = self.create_code()

        for body in ({}, {"code": ""}, {"code": 7}, {"kode": code}):
            with self.subTest(body=list(body)):
                self.post(REDEEM, body, token=self.token).expect(400, what="required")

        self.assertEqual(GiftCode.Status.active, self.status_of(code))

    def test_the_code_is_in_no_url(self) -> None:
        code = self.create_code()
        unknown = f"NOSUCH{uuid4().hex[:16].upper()}"

        responses = [
            self.lookup(code),
            self.lookup(unknown),
            self.lookup(code, self.token),
            self.redeem(unknown),
            self.redeem(code),
            self.redeem(code),
        ]

        for response in responses:
            for text_with_url in (
                response.response.url,
                response.response.request.url,
                response.response.request.path_url,
            ):
                for typed in (code, unknown, code.lower(), unknown.lower()):
                    self.assertNotIn(typed, text_with_url)
            self.assertEqual("POST", response.response.request.method)
            self.assertEqual([], response.response.history)

    def test_two_members_redeeming_the_same_code_at_the_same_moment_give_one_winner(self) -> None:
        for round_number in range(3):
            with self.subTest(round=round_number):
                code = self.create_code()
                members = [self.create_member(), self.create_member()]
                tokens = [self.login(member) for member in members]
                member_ids = [member.member_id for member in members]

                results = self.at_the_same_moment([lambda token=token: self.redeem(code, token) for token in tokens])

                statuses = sorted(result.response.status_code for result in results)
                self.assertEqual([200, 422], statuses)
                loser = next(result for result in results if result.response.status_code == 422)
                loser.expect(422, what="redeemed")
                winner_index = [result.response.status_code for result in results].index(200)

                db_session.rollback()
                gift_code = db_session.query(GiftCode).filter(GiftCode.code == code).one()
                self.assertEqual(GiftCode.Status.redeemed, gift_code.status)
                self.assertEqual(member_ids[winner_index], gift_code.redeemed_by_member_id)
                orders = (
                    db_session.query(Transaction)
                    .join(TransactionContent, TransactionContent.transaction_id == Transaction.id)
                    .filter(Transaction.member_id.in_(member_ids), TransactionContent.product_id == self.product.id)
                    .all()
                )
                self.assertEqual([gift_code.redeemed_transaction_id], [order.id for order in orders])
                loser_id = member_ids[1 - winner_index]
                self.assertEqual(
                    0, db_session.query(Span).filter(Span.member_id == loser_id, Span.type == Span.LABACCESS).count()
                )

    def test_the_same_member_redeeming_the_same_code_at_the_same_moment_gets_it_once(self) -> None:
        code = self.create_code()
        token = self.token
        member_id = self.member.member_id

        results = self.at_the_same_moment([lambda: self.redeem(code, token) for _ in range(3)])

        self.assertEqual([200, 422, 422], sorted(result.response.status_code for result in results))
        db_session.rollback()
        self.assertEqual(
            1,
            db_session.query(Transaction)
            .join(TransactionContent, TransactionContent.transaction_id == Transaction.id)
            .filter(Transaction.member_id == member_id, TransactionContent.product_id == self.product.id)
            .count(),
        )
        spans = db_session.query(Span).filter(Span.member_id == member_id, Span.type == Span.LABACCESS).all()
        self.assertEqual([60], [(span.enddate - span.startdate).days for span in spans])

    def at_the_same_moment(self, calls: list[Callable[[], Any]]) -> list[Any]:
        """Call every function in a thread of its own, starting together. The functions only use the api."""
        start = threading.Barrier(len(calls))
        results: list[Any] = [None] * len(calls)

        def run(index: int) -> None:
            try:
                start.wait(timeout=30)
                results[index] = calls[index]()
            except Exception as e:
                results[index] = e

        threads = [threading.Thread(target=run, args=(index,)) for index in range(len(calls))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return results


class GiftCodeRoutesAttemptLimitTest(GiftCodeRoutesBase):
    def test_a_member_is_limited_after_ten_misses_and_the_code_stays_redeemable_later(self) -> None:
        code = self.create_code()

        for _ in range(MAX_FAILED_ATTEMPTS_PER_MEMBER):
            self.lookup(f"NOSUCH{uuid4().hex[:16].upper()}", self.token).expect(404, what="not_found")

        limited = self.lookup(f"NOSUCH{uuid4().hex[:16].upper()}", self.token).expect(
            429, status="error", what="rate_limited"
        )
        self.assertEqual(translate("gift_codes:refusal.rate_limited"), limited.get("message"))
        # A valid code is refused as well, for lookup and redeem, and is not used up.
        self.lookup(code, self.token).expect(429, what="rate_limited")
        self.redeem(code).expect(429, what="rate_limited")
        self.assertEqual(GiftCode.Status.active, self.status_of(code))
        self.assertEqual(
            MAX_FAILED_ATTEMPTS_PER_MEMBER,
            db_session.query(GiftCodeAttempt).filter(GiftCodeAttempt.member_id == self.member.member_id).count(),
        )

        # Another member is not limited, and neither is the same member once the attempts are an hour old.
        other = self.create_member()
        self.redeem(code, self.login(other)).expect(200)
        db_session.execute(
            update(GiftCodeAttempt)
            .where(GiftCodeAttempt.id.in_(self.attempt_ids("member_id = :id", id=self.member.member_id)))
            .values(created_at=utc_now() - timedelta(hours=1, minutes=1))
        )
        db_session.commit()
        self.lookup(f"NOSUCH{uuid4().hex[:16].upper()}", self.token).expect(404, what="not_found")

    def test_misses_that_found_a_code_do_not_count(self) -> None:
        code = self.create_code(status=GiftCode.Status.cancelled)

        for _ in range(MAX_FAILED_ATTEMPTS_PER_MEMBER + 3):
            self.lookup(code, self.token).expect(200, data__reason="cancelled")


class GiftCodeRoutesInProcessTest(GiftCodeRoutesBase):
    """
    The routes called inside the test process, with an address of the test's own choosing, also one the api would
    refuse (no address at all) and many addresses in one network. The code, the database and the error handling are
    the api's.
    """

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.app = Flask("gift-code-routes-test")
        cls.app.register_blueprint(shop.service, url_prefix="/webshop")
        cls.app.register_error_handler(ApiError, error_handler_api)

    def setUp(self) -> None:
        super().setUp()
        # A documentation address range, a different /64 network for every test.
        self.ip_address = documentation_address()
        self.network = self.ip_address.removesuffix("::1")
        self.addCleanup(self.delete_attempts)

    def delete_attempts(self) -> None:
        db_session.rollback()
        self.delete_attempts_where("ip_address = :ip", ip=normalise_ip_address(self.ip_address))

    def call(self, path: str, code: str, ip_address: Optional[str] = None, token: Optional[str] = None) -> Any:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        with self.app.test_client() as client:
            response = client.post(
                path,
                json={"code": code},
                headers=headers,
                environ_base={"REMOTE_ADDR": self.ip_address if ip_address is None else ip_address},
            )
        db_session.rollback()
        return response

    def miss(self, ip_address: Optional[str] = None) -> Any:
        return self.call(LOOKUP, f"NOSUCH{uuid4().hex[:16].upper()}", ip_address)

    def test_an_ip_address_is_limited_after_thirty_misses(self) -> None:
        code = self.create_code()

        for _ in range(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS):
            self.assertEqual(404, self.miss().status_code)

        limited = self.miss()
        self.assertEqual(429, limited.status_code)
        self.assertEqual("rate_limited", limited.get_json()["what"])
        self.assertEqual(translate("gift_codes:refusal.rate_limited"), limited.get_json()["message"])
        # A valid code is refused too, also for a member who has made no miss of their own.
        self.assertEqual(429, self.call(LOOKUP, code).status_code)
        self.assertEqual(429, self.call(REDEEM, code, token=self.token).status_code)
        self.assertEqual(GiftCode.Status.active, self.status_of(code))
        self.assertEqual(
            MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS,
            db_session.query(GiftCodeAttempt)
            .filter(GiftCodeAttempt.ip_address == normalise_ip_address(self.ip_address))
            .count(),
        )

        # Other addresses are not limited, and a request that comes through the api is not affected either.
        self.assertEqual(404, self.miss(documentation_address()).status_code)
        self.assertEqual(200, self.call(LOOKUP, code, "198.51.100.7").status_code)
        self.lookup(code).expect(200)

    def test_every_address_in_an_ipv6_network_shares_the_limit(self) -> None:
        for number in range(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS):
            self.assertEqual(404, self.miss(f"{self.network}::{number + 1:x}").status_code)

        self.assertEqual(429, self.miss(f"{self.network}:ffff:ffff:ffff:ffff").status_code)
        self.assertEqual(429, self.miss(f"{self.network}:0:0:0:1").status_code)

    def test_the_limit_is_reached_by_the_mix_of_members_and_logged_out_requests(self) -> None:
        members = [self.create_member() for _ in range(3)]
        tokens = [self.login(member) for member in members]
        for number in range(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS):
            token = tokens[number % 3] if number % 2 else None
            self.assertEqual(404, self.call(LOOKUP, f"NOSUCH{uuid4().hex[:16].upper()}", token=token).status_code)

        self.assertEqual(429, self.call(LOOKUP, "NOSUCH", token=tokens[0]).status_code)
        self.assertEqual(429, self.miss().status_code)

    def test_a_request_without_an_ip_address_is_an_internal_error_and_makes_no_attempt(self) -> None:
        code = self.create_code()

        for bad_address in ("", "somewhere", "999.1.1.1"):
            with self.subTest(address=bad_address):
                response = self.call(LOOKUP, code, bad_address)
                self.assertEqual(500, response.status_code)
                self.assertNotIn(code, response.get_data(as_text=True))
        self.assertEqual(
            0,
            db_session.query(GiftCodeAttempt)
            .filter(GiftCodeAttempt.ip_address.in_(["", "somewhere", "999.1.1.1"]))
            .count(),
        )

    def test_redeem_answers_with_what_the_order_gave_when_the_package_changes_afterwards(self) -> None:
        code = self.create_code()
        redeem = shop.views.redeem_gift_code

        def redeem_and_then_change_the_package(*args: Any) -> Any:
            redeemed = redeem(*args)
            with db_session_factory() as admin_session:
                admin_session.execute(
                    update(ProductAction).where(ProductAction.product_id == self.product.id).values(value=30)
                )
                admin_session.add(
                    ProductAction(product_id=self.product.id, action_type=ProductAction.ADD_MEMBERSHIP_DAYS, value=365)
                )
                admin_session.commit()
            return redeemed

        with patch("shop.views.redeem_gift_code", redeem_and_then_change_the_package):
            response = self.call(REDEEM, code, token=self.token)

        self.assertEqual(200, response.status_code)
        self.assertEqual(
            {
                "product_id": self.product.id,
                "name": self.product.name,
                "gives": [{"action": "add_labaccess_days", "value": 60}],
            },
            response.get_json()["data"]["package"],
        )

    def add_old_attempt(self, age: timedelta) -> int:
        ip_address = documentation_address()
        attempt = GiftCodeAttempt(member_id=None, ip_address=ip_address, created_at=utc_now() - age)
        db_session.add(attempt)
        db_session.flush()
        attempt_id = attempt.id
        db_session.commit()
        self.addCleanup(self.delete_attempts_where, "ip_address = :ip", ip=ip_address)
        return attempt_id

    def test_every_request_that_records_an_attempt_deletes_attempts_older_than_24_hours(self) -> None:
        known = self.create_code()
        cancelled = self.create_code(status=GiftCode.Status.cancelled)
        requests: dict[str, Callable[[], Any]] = {
            "a lookup of a known code": lambda: self.call(LOOKUP, known),
            "a lookup of a cancelled code": lambda: self.call(LOOKUP, cancelled),
            "a redeem of a cancelled code": lambda: self.call(REDEEM, cancelled, token=self.token),
            "a lookup of an unknown code": lambda: self.miss(),
        }
        for name, request in requests.items():
            with self.subTest(request=name):
                old = self.add_old_attempt(timedelta(hours=24, minutes=1))
                recent = self.add_old_attempt(timedelta(hours=23, minutes=59))

                request()

                self.assertEqual([recent], self.attempt_ids("id IN (:old, :recent)", old=old, recent=recent))

    def test_a_rate_limited_request_deletes_attempts_older_than_24_hours(self) -> None:
        ip_address = normalise_ip_address(self.ip_address)
        db_session.add_all(
            GiftCodeAttempt(member_id=None, ip_address=ip_address, created_at=utc_now())
            for _ in range(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS)
        )
        db_session.commit()
        old = self.add_old_attempt(timedelta(hours=24, minutes=1))

        self.assertEqual(429, self.miss().status_code)

        self.assertEqual([], self.attempt_ids("id = :old", old=old))

    def capture_logs(self) -> "LogCapture":
        return LogCapture()

    def test_the_code_is_in_no_log_line(self) -> None:
        active = self.create_code()
        cancelled = self.create_code(status=GiftCode.Status.cancelled)
        expired = self.create_code(valid_until=stockholm_today() - timedelta(days=1))
        unknown = f"NOSUCH{uuid4().hex[:16].upper()}"
        without_membership = self.create_member(base_membership=False)
        codes = (active, cancelled, expired, unknown)

        with self.capture_logs() as logs:
            for code in codes:
                for typed in (code, self.typed(code)):
                    self.call(LOOKUP, typed)
                    self.call(LOOKUP, typed, token=self.token)
                    self.call(REDEEM, typed, token=self.login(without_membership))
            self.call(REDEEM, active, token=self.token)
            self.call(REDEEM, active, token=self.token)

        self.assertGreater(len(logs.lines), 0)
        for line in logs.lines:
            for code in codes:
                self.assertNotIn(code, line)
                self.assertNotIn(code.lower(), line)
                self.assertNotIn(code[4:], line)

    def test_the_code_is_in_no_log_line_when_the_database_fails(self) -> None:
        code = self.create_code()
        # A lock wait that gives up after a second, on the connection that the routes get from the pool.
        self.addCleanup(lambda: db_session.get_bind().dispose())
        db_session.execute(text("SET SESSION innodb_lock_wait_timeout = 1"))

        with db_session_factory() as other_request:
            other_request.query(GiftCode).filter(GiftCode.code == code).with_for_update().one()
            with self.capture_logs() as logs:
                response = self.call(REDEEM, code, token=self.token)
            other_request.rollback()

        self.assertEqual(500, response.status_code)
        self.assertNotIn(code, response.get_data(as_text=True))
        self.assertGreater(len(logs.lines), 0)
        for line in logs.lines:
            self.assertNotIn(code, line)
        self.assertEqual(GiftCode.Status.active, self.status_of(code))


class GiftCodeRoutesForwardedAddressTest(GiftCodeRoutesBase):
    """
    The api sits behind one reverse proxy, which appends the address it got the request from to X-Forwarded-For. These
    send the header themselves, as the proxy would, to an api that is reached directly.
    """

    def setUp(self) -> None:
        super().setUp()
        self.spoofed_address = documentation_address()
        self.addCleanup(self.delete_attempts_where, "ip_address = :ip", ip=normalise_ip_address(self.spoofed_address))

    def miss(self, forwarded_for: Optional[str]) -> Any:
        return self.post(LOOKUP, {"code": f"NOSUCH{uuid4().hex[:16].upper()}"}, headers={}, forwarded_for=forwarded_for)

    def recorded_addresses(self) -> list[str]:
        db_session.rollback()
        return [
            ip_address
            for (ip_address,) in db_session.execute(
                text("SELECT ip_address FROM webshop_gift_code_attempts WHERE ip_address IN (:client, :spoofed)"),
                {
                    "client": normalise_ip_address(self.client_address),
                    "spoofed": normalise_ip_address(self.spoofed_address),
                },
            )
        ]

    def test_the_address_the_proxy_appended_is_the_address_of_the_attempt(self) -> None:
        self.miss(f"{self.spoofed_address}, {self.client_address}").expect(404, what="not_found")

        self.assertEqual([normalise_ip_address(self.client_address)], self.recorded_addresses())

    def test_earlier_addresses_in_the_header_are_ignored(self) -> None:
        for forwarded_for in (
            self.client_address,
            f"{self.spoofed_address},{self.client_address}",
            f"{self.spoofed_address}, {self.spoofed_address}, {self.client_address}",
            f"nonsense, {self.client_address}",
        ):
            with self.subTest(forwarded_for=forwarded_for.replace(self.client_address, "CLIENT")):
                self.miss(forwarded_for).expect(404, what="not_found")

        self.assertEqual([normalise_ip_address(self.client_address)] * 4, self.recorded_addresses())

    def test_a_request_without_the_header_keeps_the_address_of_the_caller(self) -> None:
        # An authenticated request makes the api store the address it sees for the token.
        self.get("/webshop/member/current/pending_actions", token=self.token, forwarded_for=None).expect(200)
        self.post(LOOKUP, {"code": f"NOSUCH{uuid4().hex[:16].upper()}"}, token=self.token, forwarded_for=None).expect(
            404
        )

        db_session.rollback()
        (token_address,) = db_session.execute(
            text("SELECT ip FROM access_tokens WHERE access_token = :token"), {"token": self.token}
        ).one()
        recorded = [
            ip_address
            for (ip_address,) in db_session.execute(
                text("SELECT ip_address FROM webshop_gift_code_attempts WHERE member_id = :id"),
                {"id": self.member.member_id},
            )
        ]
        self.assertEqual([normalise_ip_address(token_address)], recorded)
        self.assertNotEqual(normalise_ip_address(self.client_address), recorded[0])

    def test_changing_the_first_address_does_not_get_around_the_limit(self) -> None:
        code = self.create_code()
        for _ in range(MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS):
            spoofed = documentation_address()
            self.miss(f"{spoofed}, {self.client_address}").expect(404, what="not_found")

        self.miss(f"{self.spoofed_address}, {self.client_address}").expect(429, what="rate_limited")
        self.post(
            LOOKUP, {"code": code}, headers={"X-Forwarded-For": f"{self.spoofed_address}, {self.client_address}"}
        ).expect(429, what="rate_limited")
        # Another client is not limited, and neither is a request that did not come through the proxy.
        self.miss(f"{self.client_address}, {self.spoofed_address}").expect(404, what="not_found")
        self.post(LOOKUP, {"code": code}, headers={}, forwarded_for=None).expect(200)


class GiftCodeRoutesRequestHeadersTest(GiftCodeRoutesBase):
    """
    The test base that adds X-Forwarded-For to requests, looked at from the outside: the headers that reach the http
    client. Each test makes requests of its own, so one that runs after another shows whether a wrapper was left behind.
    """

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            assert "request" not in vars(cls.api), "a test left its request wrapper on the shared api factory"
        finally:
            super().tearDownClass()

    def sent_headers(self, *args: Any, **kwargs: Any) -> dict[str, str]:
        with patch("test_aid.api.requests.request") as http_request:
            self.post(*args, **kwargs)
        return http_request.call_args.kwargs["headers"]

    def test_a_request_gets_the_address_of_the_test(self) -> None:
        headers = self.sent_headers(LOOKUP, {"code": "A"})

        self.assertEqual(self.client_address, headers["X-Forwarded-For"])
        self.assertTrue(headers["Authorization"].startswith("Bearer "))

    def test_a_request_without_an_address_sends_no_header(self) -> None:
        self.assertNotIn("X-Forwarded-For", self.sent_headers(LOOKUP, {"code": "A"}, forwarded_for=None))
        self.assertNotIn("X-Forwarded-For", self.sent_headers(LOOKUP, {"code": "A"}, headers={}, forwarded_for=None))

    def test_a_header_the_test_sends_itself_is_kept(self) -> None:
        value = f"{self.client_address}, 2001:db8::2"
        for name in ("X-Forwarded-For", "x-forwarded-for"):
            with self.subTest(name=name):
                headers = self.sent_headers(LOOKUP, {"code": "A"}, headers={name: value})

                self.assertEqual({name: value}, headers)

    def test_an_address_argument_is_sent_as_the_header(self) -> None:
        headers = self.sent_headers(LOOKUP, {"code": "A"}, headers={}, forwarded_for="2001:db8::3")

        self.assertEqual({"X-Forwarded-For": "2001:db8::3"}, headers)


class GiftCodeRoutesTrafficLogTest(GiftCodeRoutesBase):
    """
    The traffic logger, switched on, in the test process. It is not switched on in the api, so these use the routes
    with the api's before and after request hooks in an app of their own, and catch what would be written to a file.
    """

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.app = Flask("gift-code-traffic-log-test")
        cls.app.register_blueprint(shop.service, url_prefix="/webshop")
        cls.app.register_error_handler(ApiError, error_handler_api)
        cls.app.before_request(traffic_logger_init)

        def commit_traffic(response: Any) -> Any:
            traffic_logger_commit(response)
            return response

        cls.app.after_request(commit_traffic)

    def logged(self, method: str, path: str, **kwargs: Any) -> tuple[Any, str]:
        """The response, and everything the traffic logger wrote for the request."""
        files = mock_open()
        with (
            patch("service.traffic_logger.LOGGING_ENABLED", True),
            patch("service.traffic_logger.open", files, create=True),
            self.app.test_client() as client,
        ):
            response = client.open(path, method=method, environ_base={"REMOTE_ADDR": "198.51.100.9"}, **kwargs)
        db_session.rollback()
        self.assertEqual(1, files.call_count)
        written = "".join(call.args[0] for call in files().write.call_args_list)
        return response, written

    def test_the_body_and_query_of_the_gift_code_routes_are_not_logged(self) -> None:
        code = self.create_code()
        for path, expected_status in (
            (LOOKUP, 200),
            (REDEEM, 200),
            (f"{LOOKUP}?code={code}", 400),
            (f"{REDEEM}?code={code}", 400),
        ):
            with self.subTest(path=path.replace(code, "CODE")):
                body = {"code": self.typed(code)} if "?" not in path else {}
                response, written = self.logged(
                    "POST", path, json=body, headers={"Authorization": f"Bearer {self.token}"}
                )

                self.assertEqual(expected_status, response.status_code)
                entry = json.loads(written)
                self.assertEqual(path.split("?")[0], entry["request"]["url"])
                self.assertEqual("<not logged>", entry["request"]["data"])
                self.assertEqual("<not logged>", entry["request"]["query"])
                for text_in_code in (code, code.lower(), code[4:]):
                    self.assertNotIn(text_in_code, written)

    def test_the_body_is_not_logged_for_a_path_the_router_redirects(self) -> None:
        code = self.create_code()
        for path in (
            "/webshop//gift_code/lookup",
            "/webshop/gift_code/lookup/",
            "/webshop/member/current//gift_code/redeem/",
        ):
            with self.subTest(path=path):
                _, written = self.logged("POST", path, json={"code": code})

                self.assertEqual("<not logged>", json.loads(written)["request"]["data"])
                self.assertNotIn(code, written)

    def test_nothing_of_the_code_is_logged_from_the_response_to_a_redirected_request(self) -> None:
        code = self.create_code()
        for path in ("/webshop//gift_code/lookup", "/webshop/member/current//gift_code/redeem"):
            with self.subTest(path=path):
                response, written = self.logged("POST", f"{path}?code={code}", json={"code": code})

                self.assertEqual(308, response.status_code)
                self.assertIn(code, response.headers["Location"])
                entry = json.loads(written)
                self.assertNotIn(code, written)
                self.assertEqual("<not logged>", entry["response"]["headers"]["Location"])
                self.assertEqual(308, entry["response"]["status"])

    def test_the_response_to_a_gift_code_request_is_not_logged(self) -> None:
        code = self.create_code()

        response, written = self.logged("GET", f"{LOOKUP}?code={code}")

        self.assertEqual(405, response.status_code)
        entry = json.loads(written)
        self.assertEqual("<not logged>", entry["response"]["data"])
        self.assertEqual(405, entry["response"]["status"])
        self.assertNotIn(code, written)

    def test_other_requests_are_still_logged(self) -> None:
        marker = uuid4().hex

        _, written = self.logged("POST", "/webshop/not_a_gift_code_route", json={"note": marker})

        self.assertIn(marker, written)
        self.assertIn("/webshop/not_a_gift_code_route", json.loads(written)["request"]["url"])


class LogCapture(logging.Handler):
    """Collects every log line written while it is open, with the text of the exceptions that came with them."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []
        self.formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))

    def __enter__(self) -> "LogCapture":
        self.previous_level = logging.getLogger().level
        logging.getLogger().setLevel(logging.DEBUG)
        logging.getLogger().addHandler(self)
        return self

    def __exit__(self, *args: Any) -> None:
        logging.getLogger().removeHandler(self)
        logging.getLogger().setLevel(self.previous_level)
