from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, Rounded, localcontext
from logging import getLogger
from typing import Any, Dict, List, Optional, Tuple

from basic_types.enums import PriceLevel
from dataclasses_json import DataClassJsonMixin
from membership.membership import add_membership_days
from membership.models import Member, Span
from messages.message import send_message
from messages.models import MessageTemplate
from multiaccessy.invite import (
    AccessyError,
    LabaccessRequirements,
    check_labaccess_requirements,
    ensure_accessy_labaccess,
)
from service.api_definition import (
    EMPTY_CART,
    INVALID_ITEM_COUNT,
    NEGATIVE_ITEM_COUNT,
    NON_MATCHING_SUMS,
)
from service.config import config
from service.db import db_session, nested_atomic
from service.error import BadRequest, InternalServerError, NotFound
from sqlalchemy import text
from sqlalchemy.orm.exc import MultipleResultsFound, NoResultFound
from sqlalchemy.sql import func

from shop.email import (
    send_labaccess_extended_email,
    send_membership_extended_email,
    send_new_member_email,
    send_receipt_email,
)
from shop.filters import PRODUCT_FILTERS
from shop.models import (
    Product,
    ProductAction,
    StripePending,
    Transaction,
    TransactionAction,
    TransactionContent,
)
from shop.stripe_constants import MakerspaceMetadataKeys
from shop.stripe_discounts import get_discount_for_product, get_price_level_for_member
from shop.stripe_subscriptions import SubscriptionType, resume_paused_subscription
from shop.stripe_util import convert_to_stripe_amount

# If false, labaccess is synced to accessy once per week
LABACCESS_SHIPS_IMMEDIATELY_ON_PURCHASE = True

# If true, disables sending the first email about a member's membership being extended.
# This is to avoid information overload in a new member. They will already
# get the welcome email, and that one's much more important that they read.
DISABLE_FIRST_BASE_MEMBERSHIP_EXTENSION_EMAIL = True
DISABLE_FIRST_LABACCESS_EXTENSION_EMAIL = True

logger = getLogger("makeradmin")


class PaymentFailed(BadRequest):
    message = "Payment failed."


@dataclass
class CartItem(DataClassJsonMixin):
    id: int
    count: int


@dataclass
class Purchase(DataClassJsonMixin):
    cart: List[CartItem]
    expected_sum: str
    stripe_payment_method_id: str
    transaction_id: Optional[int] = None


@dataclass
class SubscriptionStart(DataClassJsonMixin):
    subscription: SubscriptionType
    expected_to_pay_now: Decimal
    expected_to_pay_recurring: Decimal


def get_stripe_token_transaction_ids(stripe_token: str) -> List[int]:
    """Ids of every transaction already linked to a given stripe object id.

    Unlike [get_source_transaction] this tolerates a token mapping to several transactions, which
    is what a stripe invoice with more than one subscription line produces.
    """
    return [
        row.transaction_id
        for row in db_session.query(StripePending).filter(StripePending.stripe_token == stripe_token).all()
    ]


def get_source_transaction(source_id: str) -> Optional[Transaction]:
    try:
        return (
            db_session.query(Transaction)
            .filter(Transaction.stripe_pending.any(StripePending.stripe_token == source_id))
            .with_for_update()
            .one()
        )
    except NoResultFound as e:
        return None
    except MultipleResultsFound as e:
        raise InternalServerError(log=f"stripe token {source_id} has multiple transactions, this is a bug") from e


def add_transaction_to_db(member_id: int, total_amount: Decimal, contents: List[TransactionContent]) -> Transaction:
    """Add a new pending transaction with its content and actions to the session, without committing."""

    transaction = Transaction(member_id=member_id, amount=total_amount, status=Transaction.Status.pending)

    db_session.add(transaction)
    db_session.flush()

    for content in contents:
        content.transaction_id = transaction.id
        db_session.add(content)
        db_session.flush()

        db_session.execute(
            text(
                """
                INSERT INTO webshop_transaction_actions (content_id, action_type, value, status)
                SELECT :content_id AS content_id, action_type, SUM(:count * value) AS value, :pending AS status
                FROM webshop_product_actions WHERE product_id=:product_id AND deleted_at IS NULL GROUP BY action_type
                """
            ),
            {
                "content_id": content.id,
                "count": content.count,
                "pending": TransactionAction.Status.pending,
                "product_id": content.product_id,
            },
        )

    return transaction


@nested_atomic
def commit_transaction_to_db(member_id: int, total_amount: Decimal, contents: List[TransactionContent]) -> Transaction:
    """Save as new transaction with transaction content in db and return it transaction."""

    return add_transaction_to_db(member_id, total_amount, contents)


def commit_fail_transaction(transaction: Transaction) -> None:
    transaction.status = Transaction.Status.failed
    db_session.add(transaction)
    db_session.flush()


def pending_actions_query(member_id: Optional[int] = None, transaction: Optional[Transaction] = None) -> Any:
    """
    Finds every item in a transaction and checks the actions it has, then checks to see if all those actions have
    been completed (and are not deleted). The actions that are valid for a transaction are precisely those that
    existed at the time the transaction was made. Therefore if an action is added to a product in the future,
    that action will *not* be retroactively applied to all existing transactions.
    """

    query = (
        db_session.query(TransactionAction, TransactionContent, Transaction)
        .join(TransactionAction.content)
        .join(TransactionContent.transaction)
        .filter(TransactionAction.status == TransactionAction.Status.pending)
        .filter(Transaction.status == Transaction.Status.completed)
    )

    if transaction:
        query = query.filter(Transaction.id == transaction.id)

    if member_id is not None:
        query = query.filter(Transaction.member_id == member_id)
    else:
        # Exclude transactions with member_id set to None (Gift cards)
        query = query.filter(Transaction.member_id.isnot(None))

    return query


def pending_action_value_sum(member_id: int, action_type: str) -> int:
    """
    Sum all pending actions of type action_type for specified member
    """

    return int(
        pending_actions_query(member_id=member_id)
        .filter(TransactionAction.action_type == action_type)
        .with_entities(func.coalesce(func.sum(TransactionAction.value), 0))
        .scalar()
    )


def complete_pending_action(action: TransactionAction) -> None:
    action.status = TransactionAction.Status.completed
    action.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db_session.add(action)
    db_session.flush()


def activate_paused_labaccess_subscription(member_id: int, earliest_start_at: datetime) -> None:
    member = db_session.get(Member, member_id)
    if member is None:
        raise BadRequest(f"Unable to find member with id {member_id}")
    if member.stripe_labaccess_subscription_id is not None:
        resume_paused_subscription(member, SubscriptionType.LAB, earliest_start_at, test_clock=None)


def ship_add_labaccess_action(
    action: TransactionAction, transaction: Transaction, current_time: datetime, skip_ensure_accessy: bool = False
) -> None:
    days_to_add = action.value
    assert days_to_add is not None
    assert transaction.member_id is not None, "Trying to ship labaccess action for a transaction without a member_id"

    state = check_labaccess_requirements(transaction.member_id)
    if state != LabaccessRequirements.OK:
        logger.info(
            f"skipping ship_add_labaccess_action because member {transaction.member_id} failed check_labaccess_requirements with {state}"
        )
        return

    # Check if the member has ever had labaccess before
    is_first_extension_time = not any(span.type == Span.LABACCESS for span in transaction.member.spans)

    assert transaction.created_at is not None
    earliest_start_date = max(current_time, transaction.created_at.astimezone(timezone.utc))
    labaccess_end = add_membership_days(
        transaction.member_id,
        Span.LABACCESS,
        days=days_to_add,
        creation_reason=f"transaction_action_id: {action.id}, transaction_id: {transaction.id}",
        # Note: passing created_at here is important during tests which use a simulated time
        earliest_start_date=earliest_start_date.date(),
    ).labaccess_end
    logger.info(f"Adding labaccess ({days_to_add} days) for member {transaction.member_id} until {labaccess_end}")

    assert labaccess_end

    # After a member has been granted labaccess, we want to make sure that their subscription is active.
    # It may already be active, but if it's paused, we want to resume it.
    # Note: passing earliest_start_date here is important during tests which use a simulated time
    activate_paused_labaccess_subscription(transaction.member_id, earliest_start_date)
    complete_pending_action(action)

    if not (DISABLE_FIRST_BASE_MEMBERSHIP_EXTENSION_EMAIL and is_first_extension_time):
        send_labaccess_extended_email(transaction.member_id, days_to_add, labaccess_end)

    if not skip_ensure_accessy:
        ensure_accessy_labaccess(member_id=transaction.member_id)


def ship_add_membership_action(action: TransactionAction, transaction: Transaction, current_time: datetime) -> None:
    days_to_add = action.value
    assert days_to_add is not None
    assert transaction.created_at is not None
    assert transaction.member_id is not None, "Trying to ship membership action for a transaction without a member_id"

    # Check if the member has ever had membership before
    is_first_extension_time = not any(span.type == Span.MEMBERSHIP for span in transaction.member.spans)

    membership_end = add_membership_days(
        transaction.member_id,
        Span.MEMBERSHIP,
        days=days_to_add,
        creation_reason=f"transaction_action_id: {action.id}, transaction_id: {transaction.id}",
        # Note: passing created_at here is important during tests which use a simulated time
        earliest_start_date=max(current_time, transaction.created_at.astimezone(timezone.utc)).date(),
    ).membership_end

    assert membership_end

    complete_pending_action(action)

    if not (DISABLE_FIRST_BASE_MEMBERSHIP_EXTENSION_EMAIL and is_first_extension_time):
        send_membership_extended_email(transaction.member_id, days_to_add, membership_end)


def send_price_level_email(member: Member) -> None:
    if PriceLevel(member.price_level) != PriceLevel.Normal:
        admin_email = config.get("ADMIN_EMAIL", default="")
        if admin_email == "":
            logger.warning(f"ADMIN_EMAIL not set, cannot send price level email for member {member.member_id}")
        else:
            send_message(MessageTemplate.NEW_LOW_INCOME_MEMBER, member, recipient=admin_email)


def activate_member(member: Member) -> None:
    logger.info(f"activating member {member.member_id}")
    member.deleted_at = None
    member.pending_activation = False
    db_session.add(member)
    db_session.flush()
    send_new_member_email(member)
    send_price_level_email(member)


def create_transaction(member_id: int, purchase: Purchase) -> Transaction:
    total_amount, contents = validate_order(member_id, purchase.cart, purchase.expected_sum)
    transaction = commit_transaction_to_db(member_id=member_id, total_amount=total_amount, contents=contents)

    logger.info(f"created transaction {transaction.id}, total_amount={total_amount}, member_id={member_id}")

    return transaction


def complete_transaction(transaction: Transaction) -> None:
    assert transaction.status == Transaction.Status.pending

    transaction.status = Transaction.Status.completed
    db_session.add(transaction)
    db_session.flush()
    logger.info(
        f"completing transaction {transaction.id}, payment confirmed"
        f", sending email receipt to member {transaction.member_id}"
    )
    send_receipt_email(transaction)


def ship_orders(
    ship_add_labaccess: bool = True,
    transaction_filter: Optional[Transaction] = None,
    member_id: Optional[int] = None,
    current_time: Optional[datetime] = None,
    skip_ensure_accessy: bool = False,
) -> None:
    """
    Completes all orders for purchasing lab access and updates existing keys with new dates.
    If a user does not meet requirements for order (for example labaccess needs phone, signed agreement etc), then the order will remain as not completed.
    If transaction is set this is done only for that transaction.
    With skip_ensure_accessy the caller updates Accessy itself, for example after committing.
    """
    if current_time is None:
        current_time = datetime.now(timezone.utc)

    for action, content, transaction in pending_actions_query(member_id=member_id, transaction=transaction_filter):
        if ship_add_labaccess and action.action_type == ProductAction.ADD_LABACCESS_DAYS:
            try:
                ship_add_labaccess_action(
                    action, transaction, current_time=current_time, skip_ensure_accessy=skip_ensure_accessy
                )
            except AccessyError as e:
                logger.warning(
                    f"failed to ensure accessy labacess, skipping, member (id {transaction.member_id}, number {transaction.member.member_number}) can self service add later: {e}"
                )

        if action.action_type == ProductAction.ADD_MEMBERSHIP_DAYS:
            ship_add_membership_action(action, transaction, current_time=current_time)


def ship_labaccess_orders(
    member_id: Optional[int] = None, skip_ensure_accessy: bool = False, current_time: Optional[datetime] = None
) -> None:
    if current_time is None:
        current_time = datetime.now(timezone.utc)
    for action, content, transaction in pending_actions_query(member_id=member_id):
        if action.action_type == ProductAction.ADD_LABACCESS_DAYS:
            ship_add_labaccess_action(
                action, transaction, skip_ensure_accessy=skip_ensure_accessy, current_time=current_time
            )


def complete_paid_transaction(transaction: Transaction, skip_ensure_accessy: bool = False) -> None:
    """Complete a transaction whose payment is confirmed and ship its orders, without committing."""
    complete_transaction(transaction)

    member: Member = transaction.member
    if member.pending_activation:
        # Members are activated when they make their first purchase
        activate_member(transaction.member)

    ship_orders(
        ship_add_labaccess=LABACCESS_SHIPS_IMMEDIATELY_ON_PURCHASE,
        transaction_filter=transaction,
        skip_ensure_accessy=skip_ensure_accessy,
    )


@nested_atomic
def payment_success(transaction: Transaction) -> None:
    complete_paid_transaction(transaction)


def refuse_gift_packages(cart: List[CartItem]) -> None:
    """
    Gift packages are given through gift codes, so they cannot be bought directly. Any product that has the
    gift_package key is refused, whatever the value. This runs before anything else is done for the cart.
    """
    products = {
        product.id: product
        for product in db_session.query(Product)
        .filter(Product.id.in_([item.id for item in cart]), Product.deleted_at.is_(None))
        .all()
    }
    for item in cart:
        product = products.get(item.id)
        if product is None:
            # The cart loop reports unknown products as not found.
            continue
        if MakerspaceMetadataKeys.GIFT_PACKAGE.value in product.product_metadata:
            raise BadRequest(message=f"Product {item.id} is a gift package and cannot be purchased directly.")


def process_cart(member_id: int, cart: List[CartItem]) -> Tuple[Decimal, List[TransactionContent]]:
    refuse_gift_packages(cart)

    contents = []
    labaccess_in_cart = False
    base_membership_in_cart = False

    member = db_session.get(Member, member_id)
    if member is None:
        raise NotFound(message=f"Could not find member with id {member_id}.")
    price_level = get_price_level_for_member(member)
    member_has_base_membership = Span.MEMBERSHIP in [span.type for span in member.spans if span.enddate >= date.today()]

    with localcontext() as ctx:
        ctx.clear_flags()
        total_amount = Decimal(0)

        for item in cart:
            try:
                product_id = item.id
                product = db_session.query(Product).filter(Product.id == product_id, Product.deleted_at.is_(None)).one()
            except NoResultFound:
                raise NotFound(message=f"Could not find product with id {product_id}.")

            if product.price < 0:
                raise InternalServerError(log=f"Product {product_id} has a negative price.")

            count = item.count

            if count <= 0:
                raise BadRequest(
                    message=f"Bad product count for product {product_id}.",
                    what=NEGATIVE_ITEM_COUNT,
                )

            subscription_type = product.get_metadata(MakerspaceMetadataKeys.SUBSCRIPTION_TYPE, None)
            if subscription_type is not None:
                if count != product.smallest_multiple:
                    raise BadRequest(
                        f"Bad count for subscription product {product_id}. Count must be exactly {product.smallest_multiple}, was {count}.",
                        what=INVALID_ITEM_COUNT,
                    )

            if count % product.smallest_multiple != 0:
                raise BadRequest(
                    f"Bad count for product {product_id}, must be in multiples "
                    f"of {product.smallest_multiple}, was {count}.",
                    what=INVALID_ITEM_COUNT,
                )

            if product.filter:
                PRODUCT_FILTERS[product.filter](item, member_id)

            special_product_id = product.get_metadata(MakerspaceMetadataKeys.SPECIAL_PRODUCT_ID, None)
            if subscription_type == SubscriptionType.LAB or special_product_id == "single_labaccess_month":
                labaccess_in_cart = True

            if subscription_type == SubscriptionType.MEMBERSHIP or special_product_id == "single_membership_year":
                base_membership_in_cart = True

            discount = get_discount_for_product(product, price_level)

            amount = Decimal(product.price) * Decimal(count) * (1 - discount.fraction_off)
            total_amount += amount

            content = TransactionContent(product_id=product_id, count=count, amount=amount)
            contents.append(content)

        validate_labaccess_puchase_with_valid_base_membership(
            labaccess_in_cart,
            member_has_base_membership,
            base_membership_in_cart,
        )

        if ctx.flags[Rounded]:
            # This can possibly happen with huge values, I suppose they will be caught below anyway but it's good to
            # catch in any case.
            raise InternalServerError("Internal server error", log="Rounding error when calculating cart sum.")

    return total_amount, contents


def validate_order(
    member_id: int, cart: List[CartItem], expected_amount: str
) -> Tuple[Decimal, List[TransactionContent]]:
    """Validate that the expected amount matches what in the cart. Returns total_amount and cart items."""

    if not cart:
        raise BadRequest(message="No items in cart.", what=EMPTY_CART)

    total_amount, unsaved_contents = process_cart(member_id, cart)

    # Ensure that the frontend hasn't calculated the amount to pay incorrectly
    if abs(total_amount - Decimal(expected_amount)) > Decimal("0.01"):
        raise BadRequest(
            f"Expected total amount to pay to be {expected_amount} but the cart items actually sum to {total_amount}.",
            what=NON_MATCHING_SUMS,
        )

    if total_amount < 5:
        raise BadRequest("Total amount too small, must be at least 5 SEK.")

    if total_amount > 10000:
        raise BadRequest("Maximum amount is 10 000 SEK.")

    # Assert that the amount can be converted to a valid stripe amount.
    convert_to_stripe_amount(total_amount)

    return total_amount, unsaved_contents


def validate_labaccess_puchase_with_valid_base_membership(
    labaccess_in_cart: bool, member_has_base_membership: bool, base_membership_in_cart: bool
) -> None:
    if labaccess_in_cart and not (member_has_base_membership or base_membership_in_cart):
        raise BadRequest(
            "Could not purchase selected subscription. Please buy the base annual membership before lab access."
        )
