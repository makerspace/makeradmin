from datetime import datetime, timezone
from logging import getLogger
from random import randint, uniform
from time import sleep
from typing import Callable, Optional, TypeVar

from core.models import AccessToken, PasswordResetToken
from core.service_users import TEST_SERVICE_USER_ID
from faker import Faker
from membership.models import Box, Group, Key, Member, Permission, PhoneNumberChangeRequest, Span
from messages.models import Message
from service.db import db_session
from shop.models import (
    Product,
    ProductAccountsCostCenters,
    ProductAction,
    ProductCategory,
    Transaction,
    TransactionAccount,
    TransactionContent,
    TransactionCostCenter,
)
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from test_aid.obj import ObjFactory
from test_aid.test_util import random_str

logger = getLogger("makeradmin")

MYSQL_DEADLOCK_ERROR = 1213

T = TypeVar("T")


def is_deadlock(error: OperationalError) -> bool:
    """True if the database picked this transaction as the victim of a deadlock (MySQL error 1213)."""
    args = getattr(error.orig, "args", ())
    return len(args) > 0 and args[0] == MYSQL_DEADLOCK_ERROR


def retry_on_deadlock(operation: Callable[[], T], attempts: int = 5) -> T:
    """Run operation, and run it again after a rollback if MySQL aborted it because of a deadlock. Tests running in
    parallel can deadlock on the unique display_order indexes of the shop tables, and MySQL's advice for error 1213 is
    to retry the transaction. Other errors are raised at once. operation must commit what it changes, and be safe to
    run again from the start since the rollback discards everything it did."""
    for attempt in range(1, attempts + 1):
        try:
            return operation()
        except OperationalError as e:
            db_session.rollback()
            if not is_deadlock(e) or attempt == attempts:
                raise
            logger.warning(f"deadlock in test setup, retrying (attempt {attempt} of {attempts})")
            sleep(uniform(0.05, 0.25) * attempt)
    raise AssertionError("attempts must be at least 1")


class DbFactory:
    """Create entities directly in the db, uses db_session to access the db so it can be used for both remote db
    access and in memory db."""

    def __init__(self, test, obj_factory: Optional[ObjFactory] = None) -> None:
        self.test = test
        self.obj = obj_factory

        self.fake = Faker("sv_SE")

        self.access_token: Optional[AccessToken] = None
        self.member: Optional[Member] = None
        self.group: Optional[Group] = None
        self.span: Optional[Span] = None
        self.key: Optional[Key] = None
        self.permission: Optional[Permission] = None
        self.message: Optional[Message] = None
        self.box: Optional[Box] = None
        self.category: Optional[ProductCategory] = None
        self.product: Optional[Product] = None
        self.action: Optional[ProductAction] = None
        self.password_reset_token: Optional[PasswordResetToken] = None
        self.phone_request: Optional[PhoneNumberChangeRequest] = None
        self.transaction: Optional[Transaction] = None
        self.transaction_content: Optional[TransactionContent] = None
        self.transaction_account: Optional[TransactionAccount] = None
        self.transaction_cost_center: Optional[TransactionCostCenter] = None
        self.product_account_cost_center: Optional[ProductAccountsCostCenters] = None

    def create_access_token(self, **kwargs) -> AccessToken:
        obj = dict(
            user_id=TEST_SERVICE_USER_ID,
            access_token=random_str(),
            browser=f"a-browser-{random_str()}",
            ip=f"{randint(0, 255)}.{randint(0, 255)}.{randint(0, 255)}.{randint(0, 255)}",
            expires=self.test.datetime(days=1),
        )
        obj.update(kwargs)
        self.access_token = AccessToken(**obj)
        db_session.add(self.access_token)
        db_session.commit()
        return self.access_token

    def create_member(self, **kwargs) -> Member:
        assert self.obj is not None
        obj = self.obj.create_member(**kwargs)
        self.member = Member(**obj, member_number=self.get_member_number())
        db_session.add(self.member)
        db_session.commit()
        return self.member

    def create_phone_request(self, **kwargs) -> PhoneNumberChangeRequest:
        assert self.obj is not None
        obj = self.obj.create_phone_request(**kwargs)
        self.phone_request = PhoneNumberChangeRequest(**obj, member=self.member)
        db_session.add(self.phone_request)
        db_session.commit()
        return self.phone_request

    def create_box(self, **kwargs) -> Box:
        assert self.member is not None
        obj = dict(
            member_id=self.member.member_id,
            box_label_id=randint(int(1e9), int(9e9)),
            session_token=random_str(),
        )
        obj.update(kwargs)
        self.box = Box(**obj)
        db_session.add(self.box)
        db_session.commit()
        return self.box

    def create_group(self, **kwargs) -> Group:
        assert self.obj is not None
        obj = self.obj.create_group(**kwargs)
        self.group = Group(**obj)
        db_session.add(self.group)
        db_session.commit()
        return self.group

    def create_span(self, **kwargs) -> Span:
        assert self.obj is not None
        if "member" in kwargs:
            member = kwargs.pop("member")
        else:
            assert self.member is not None
            member = self.member

        obj = self.obj.create_span(**kwargs)
        self.span = Span(**obj, member=member)
        db_session.add(self.span)
        db_session.commit()
        return self.span

    def create_key(self, **kwargs) -> Key:
        assert self.obj is not None
        if "member" in kwargs:
            member = kwargs.pop("member")
        else:
            assert self.member is not None
            member = self.member

        obj = self.obj.create_key(**kwargs)
        self.key = Key(**obj, member=member)
        db_session.add(self.key)
        db_session.commit()
        return self.key

    def create_message(self, member: Optional[Member] = None, **kwargs) -> Message:
        member = member or self.member
        assert member is not None

        obj = dict(
            member=member,
            subject=random_str(),
            body=self.fake.bs(),
            recipient=member.email if member else self.fake.email(),
            status=Message.QUEUED,
            recipient_type="email",
        )
        obj.update(**kwargs)
        self.message = Message(**obj)
        db_session.add(self.message)
        db_session.commit()
        return self.message

    def create_permission(self, **kwargs) -> Permission:
        obj = dict(
            permission=random_str(),
        )
        obj.update(kwargs)
        self.permission = Permission(**obj)
        db_session.add(self.permission)
        db_session.commit()
        return self.permission

    def get_member_number(self) -> int:
        # Ugly but will work most of the time.
        while True:
            member_number = randint(5000, 2000000)
            sql = "SELECT 1 FROM membership_members WHERE member_number = :number"
            if db_session.execute(text(sql), params=dict(number=member_number)).first() is None:
                break
        return member_number

    def create_category(self, **kwargs) -> ProductCategory:
        assert self.obj is not None
        obj = self.obj.create_category(**kwargs)
        self.category = ProductCategory(**obj)
        db_session.add(self.category)
        db_session.commit()
        return self.category

    def delete_category(self, id: Optional[int] = None) -> None:
        """Mark the category as deleted, the way the api does. Rows are kept because transactions refer to products."""
        category_id = id
        if category_id is None:
            assert self.category is not None
            category_id = self.category.id
        assert category_id is not None
        db_session.query(ProductCategory).filter(ProductCategory.id == category_id).update(
            {ProductCategory.deleted_at: datetime.now(timezone.utc).replace(tzinfo=None)}
        )
        db_session.commit()

    def create_product(self, **kwargs) -> Product:
        assert self.obj is not None
        if self.category:
            kwargs.setdefault("category_id", self.category.id)

        obj = self.obj.create_product(**kwargs)

        self.product = Product(**obj)
        db_session.add(self.product)
        db_session.flush()
        return self.product

    def delete_product(self, id: Optional[int] = None) -> None:
        """Mark the product as deleted, the way the api does. Rows are kept because transactions refer to products."""
        product_id = id
        if product_id is None:
            assert self.product is not None
            product_id = self.product.id
        assert product_id is not None
        db_session.query(Product).filter(Product.id == product_id).update(
            {Product.deleted_at: datetime.now(timezone.utc).replace(tzinfo=None)}
        )
        db_session.commit()

    def create_product_action(self, **kwargs) -> ProductAction:
        assert self.obj is not None
        if self.product:
            kwargs.setdefault("product_id", self.product.id)

        obj = self.obj.create_product_action(**kwargs)
        self.action = ProductAction(**obj)
        db_session.add(self.action)
        db_session.flush()
        return self.action

    def create_password_reset_token(self, member: Optional[Member] = None, **kwargs) -> PasswordResetToken:
        member = member or self.member
        assert member is not None

        if "member_id" not in kwargs:
            kwargs["member_id"] = member.member_id
        if "token" not in kwargs:
            kwargs["token"] = (random_str(),)
        self.password_reset_token = PasswordResetToken(**kwargs)
        db_session.add(self.password_reset_token)
        db_session.commit()
        return self.password_reset_token

    def create_transaction(self, **kwargs) -> Transaction:
        assert self.obj is not None
        obj = self.obj.create_transaction(**kwargs)
        self.transaction = Transaction(**obj)
        db_session.add(self.transaction)
        db_session.commit()
        return self.transaction

    def create_transaction_content(self, **kwargs) -> TransactionContent:
        assert self.obj is not None
        obj = self.obj.create_transaction_content(**kwargs)
        self.transaction_content = TransactionContent(**obj)
        db_session.add(self.transaction_content)
        db_session.commit()
        return self.transaction_content

    def create_transaction_account(self, **kwargs) -> TransactionAccount:
        assert self.obj is not None
        obj = self.obj.create_transaction_account(**kwargs)
        self.transaction_account = TransactionAccount(**obj)
        db_session.add(self.transaction_account)
        db_session.commit()
        return self.transaction_account

    def create_transaction_cost_center(self, **kwargs) -> TransactionCostCenter:
        assert self.obj is not None
        obj = self.obj.create_transaction_cost_center(**kwargs)
        self.transaction_cost_center = TransactionCostCenter(**obj)
        db_session.add(self.transaction_cost_center)
        db_session.commit()
        return self.transaction_cost_center

    def create_product_account_cost_center(self, **kwargs) -> ProductAccountsCostCenters:
        assert self.obj is not None
        obj = self.obj.create_product_account_cost_center(**kwargs)
        self.product_account_cost_center = ProductAccountsCostCenters(**obj)
        db_session.add(self.product_account_cost_center)
        db_session.commit()
        return self.product_account_cost_center
