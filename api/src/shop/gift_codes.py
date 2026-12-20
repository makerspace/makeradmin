"""
Look up and redeem gift codes.

A gift code gives a package product. Redeeming it creates a completed 0 kr order for the member, the same way the
admin "gift product" page does, so access is added after the member's current end date and the receipt email is sent.

Nothing here logs, stores or puts the typed code in an exception, because anyone who has the code can redeem it.
Failed attempts are stored with the member and IP address only.
"""

import enum
import ipaddress
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterator, Optional
from zoneinfo import ZoneInfo

from membership.membership import get_membership_summary
from membership.models import Member
from multiaccessy.invite import ensure_accessy_labaccess
from service.db import db_session, db_session_factory, has_flushed_changes, nested_atomic
from service.error import GENERIC_500_ERROR_MESSAGE, BadRequest, InternalServerError, NotFound
from service.logging import logger
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError

from shop.models import (
    GiftCode,
    GiftCodeAttempt,
    Product,
    ProductAction,
    TransactionAction,
    TransactionContent,
    stored_gift_code,
)
from shop.transactions import (
    add_transaction_to_db,
    complete_paid_transaction,
    validate_labaccess_puchase_with_valid_base_membership,
)

MAX_FAILED_ATTEMPTS_PER_MEMBER = 10
MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS = 30
FAILED_ATTEMPT_WINDOW = timedelta(hours=1)
FAILED_ATTEMPT_RETENTION = timedelta(hours=24)

STOCKHOLM = ZoneInfo("Europe/Stockholm")


class GiftCodeRefusal(str, enum.Enum):
    """Why a code that exists cannot be redeemed."""

    redeemed = "redeemed"
    cancelled = "cancelled"
    expired = "expired"
    # The package only gives access, and the member has no base membership to add it to.
    base_membership_required = "base_membership_required"


class GiftCodeError(Exception):
    """Base class of the refusals. None of them carries the typed code."""


class GiftCodeNotFound(GiftCodeError):
    """No code matches what was typed."""


class GiftCodeRefused(GiftCodeError):
    def __init__(self, reason: GiftCodeRefusal) -> None:
        super().__init__(f"gift code refused: {reason.value}")
        self.reason = reason


class GiftCodeRateLimited(GiftCodeError):
    """Too many failed attempts from the member or the IP address in the last hour."""


@dataclass(frozen=True)
class GiftCodeLookup:
    """What a code gives and whether it can be redeemed. It holds nothing about who bought the code."""

    product: Product
    refusal: Optional[GiftCodeRefusal]

    @property
    def can_redeem(self) -> bool:
        return self.refusal is None


def current_time() -> datetime:
    return datetime.now(timezone.utc)


def stockholm_today() -> date:
    return current_time().astimezone(STOCKHOLM).date()


def utc_now() -> datetime:
    """
    The time as the database stores it, UTC and whole seconds. MySQL rounds a fraction of a second to the nearest
    second when it stores it, and a time just before midnight would end up on the next day.
    """
    return current_time().replace(tzinfo=None, microsecond=0)


def normalise_ip_address(ip_address: str) -> str:
    """
    The form in which attempts are counted. An IPv6 address stands for its /64 network, because one household or
    device gets a whole /64 and can use any address in it. An IPv4-mapped IPv6 address counts as the IPv4 address.
    Raises ValueError when the text is not an IP address.
    """
    address = ipaddress.ip_address(ip_address.strip())
    if isinstance(address, ipaddress.IPv4Address):
        return str(address)
    if address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(ipaddress.IPv6Address(int(address) >> 64 << 64))


def reserve_attempt(member_id: Optional[int], ip_address: str) -> int:
    """
    Record an attempt before the code is looked up, and raise GiftCodeRateLimited (removing the attempt again) when
    that takes the member or the IP address over its limit in the last hour. Recording first and counting after means
    that requests running at the same moment see each other, so they cannot all slip in under the limit.

    This uses its own session and commits at once, so it neither commits nor rolls back what the caller has pending,
    and keeps no lock. Returns the id of the attempt.
    """
    now = utc_now()
    since = now - FAILED_ATTEMPT_WINDOW
    with db_session_factory() as session:
        attempt = GiftCodeAttempt(member_id=member_id, ip_address=ip_address, created_at=now)
        session.add(attempt)
        session.flush()
        attempt_id = attempt.id
        session.commit()

        ip_attempts = (
            session.query(GiftCodeAttempt)
            .filter(GiftCodeAttempt.ip_address == ip_address, GiftCodeAttempt.created_at >= since)
            .count()
        )
        member_attempts = 0
        if member_id is not None:
            member_attempts = (
                session.query(GiftCodeAttempt)
                .filter(GiftCodeAttempt.member_id == member_id, GiftCodeAttempt.created_at >= since)
                .count()
            )
        if ip_attempts > MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS or member_attempts > MAX_FAILED_ATTEMPTS_PER_MEMBER:
            session.query(GiftCodeAttempt).filter(GiftCodeAttempt.id == attempt_id).delete()
            session.commit()
            raise GiftCodeRateLimited()
    return attempt_id


def release_attempt(attempt_id: int) -> None:
    """Remove an attempt that turned out not to be a miss. A failure here only leaves the attempt counted."""
    try:
        with db_session_factory() as session:
            session.query(GiftCodeAttempt).filter(GiftCodeAttempt.id == attempt_id).delete()
            session.commit()
    except SQLAlchemyError as e:
        logger.warning(f"could not remove gift code attempt {attempt_id}: {type(e).__name__}")


def delete_old_attempts() -> None:
    """
    Delete the attempts older than the retention. This is a transaction of its own, because deleting a range and
    inserting in the same transaction can deadlock with another request doing the same.
    """
    try:
        with db_session_factory() as session:
            session.query(GiftCodeAttempt).filter(
                GiftCodeAttempt.created_at < utc_now() - FAILED_ATTEMPT_RETENTION
            ).delete()
            session.commit()
    except SQLAlchemyError as e:
        logger.warning(f"could not delete old gift code attempts: {type(e).__name__}")


@contextmanager
def failed_attempt_guard(member_id: Optional[int], ip_address: str) -> Iterator[None]:
    """
    Counts the attempt as a failure when the block raises GiftCodeNotFound, and not otherwise. Raises
    GiftCodeRateLimited without running the block when the member or the IP address has used up its attempts. Every
    request deletes the attempts that are older than the retention, whatever its outcome.
    """
    normalised_ip_address = normalise_ip_address(ip_address)
    delete_old_attempts()
    attempt_id = reserve_attempt(member_id, normalised_ip_address)
    missed = False
    try:
        yield
    except GiftCodeNotFound:
        missed = True
        raise
    finally:
        if not missed:
            release_attempt(attempt_id)


def find_gift_code(code: str, lock: bool = False) -> Optional[GiftCode]:
    """
    Find the code that the typed text stands for. With `lock` the row is read again from the database and locked
    until the transaction ends, so that two requests cannot redeem the same code.
    """
    normalised = stored_gift_code(code)
    if normalised is None:
        return None
    query = db_session.query(GiftCode).filter(GiftCode.code == normalised)
    if lock:
        # Without populate_existing a row that is already loaded in the session keeps the status it had then.
        query = query.populate_existing().with_for_update()

    failure: Optional[str] = None
    try:
        gift_code = query.one_or_none()
    except SQLAlchemyError as e:
        # The exception carries the query's parameters, which include the code, and the error handlers log it.
        failure = type(e).__name__
    if failure is not None:
        # Raised outside the except block, so that the original exception is not attached as the context.
        raise InternalServerError(message=GENERIC_500_ERROR_MESSAGE, log=f"gift code lookup failed: {failure}")

    # The database compares with a collation that ignores accents, so a typed code with accents can match a stored
    # one. Only an exact match counts.
    if gift_code is None or gift_code.code != normalised:
        return None
    return gift_code


def gift_package(product: Product) -> dict[str, Any]:
    """What a package product gives now, in the form the routes return it."""
    actions = (
        db_session.query(ProductAction)
        .filter(ProductAction.product_id == product.id, ProductAction.deleted_at.is_(None))
        .order_by(ProductAction.id)
    )
    return {
        "product_id": product.id,
        "name": product.name,
        "gives": [{"action": action.action_type, "value": action.value} for action in actions],
    }


def redeemed_gift_package(gift_code: GiftCode) -> dict[str, Any]:
    """
    What the redeemed code's order gave. The actions are the ones copied onto the order, so the answer stays right if
    an admin changes the package after the redemption.
    """
    assert gift_code.redeemed_transaction_id is not None
    product = db_session.get(Product, gift_code.product_id)
    assert product is not None
    actions = (
        db_session.query(TransactionAction)
        .join(TransactionContent, TransactionAction.content_id == TransactionContent.id)
        .filter(TransactionContent.transaction_id == gift_code.redeemed_transaction_id)
        .order_by(TransactionAction.id)
    )
    return {
        "product_id": product.id,
        "name": product.name,
        "gives": [{"action": action.action_type, "value": action.value} for action in actions],
    }


def refusal_for(
    gift_code: GiftCode, product: Product, member: Optional[Member], today: date, lock_actions: bool = False
) -> Optional[GiftCodeRefusal]:
    """
    The reason the code cannot be redeemed, or None. The member is only checked when it is given. With `lock_actions`
    the package's actions are read with a lock, so that an admin cannot change them before the order copies them.
    """
    if gift_code.status == GiftCode.Status.redeemed:
        return GiftCodeRefusal.redeemed
    if gift_code.status == GiftCode.Status.cancelled:
        return GiftCodeRefusal.cancelled
    if today > gift_code.valid_until:
        return GiftCodeRefusal.expired

    if member is not None:
        actions = db_session.query(ProductAction.action_type).filter(
            ProductAction.product_id == product.id, ProductAction.deleted_at.is_(None)
        )
        if lock_actions:
            actions = actions.with_for_update(read=True)
        action_types = {action_type for (action_type,) in actions}
        try:
            validate_labaccess_puchase_with_valid_base_membership(
                labaccess_in_cart=ProductAction.ADD_LABACCESS_DAYS in action_types,
                member_has_base_membership=get_membership_summary(member.member_id, at_date=today).membership_active,
                base_membership_in_cart=ProductAction.ADD_MEMBERSHIP_DAYS in action_types,
            )
        except BadRequest:
            return GiftCodeRefusal.base_membership_required

    return None


def is_removed(member: Member) -> bool:
    """
    A member with `deleted_at` set is either removed or still signing up. A member who is signing up has
    `pending_activation` set and is activated by their first order, which can be a gift code. Only a member that is
    not signing up counts as removed.
    """
    return member.deleted_at is not None and not member.pending_activation


def lookup_gift_code(code: str, member_id: Optional[int], ip_address: str) -> GiftCodeLookup:
    """
    Tell what a code gives and whether it can be redeemed by the member (anyone when not logged in). A code that does
    not exist counts as a failed attempt.
    """
    member = db_session.get(Member, member_id) if member_id is not None else None
    if member is not None and is_removed(member):
        # A removed member can still hold a valid token. It is looked up, and counted, like a visitor.
        member = None
    with failed_attempt_guard(member.member_id if member is not None else None, ip_address):
        gift_code = find_gift_code(code)
        if gift_code is None:
            raise GiftCodeNotFound()

        product = db_session.get(Product, gift_code.product_id)
        assert product is not None
        return GiftCodeLookup(product=product, refusal=refusal_for(gift_code, product, member, stockholm_today()))


def redeem_gift_code(code: str, member_id: int, ip_address: str) -> GiftCode:
    """
    Give the member the code's package. Raises GiftCodeNotFound (counts as a failed attempt), GiftCodeRefused and
    GiftCodeRateLimited. Everything is committed together or not at all. Door access is updated after the commit,
    so a rollback cannot leave a grant behind in Accessy.

    The caller's session must have no pending changes and nothing flushed, and the caller must not hold uncommitted
    writes made with plain SQL either, because the transaction the caller has open is committed first and a refused
    redemption would save those writes. Pending or flushed changes in the session raise RuntimeError before anything is
    committed, so that a flush of them cannot fail with an error that carries a gift code. Writes made with plain SQL
    cannot be seen, so the caller has to make sure of that. The transaction is ended because MySQL gives a transaction
    the data as it was when the transaction first read, and a request has usually read something by now. Without a new
    transaction, a redemption that waited for another one by the same member would not see the days that one added.
    """
    if db_session.new or db_session.dirty or db_session.deleted:
        raise RuntimeError("redeem_gift_code needs a session without pending changes")
    if has_flushed_changes(db_session):
        raise RuntimeError("redeem_gift_code needs a session without flushed changes")
    db_session.commit()

    with failed_attempt_guard(member_id, ip_address):
        gift_code, labaccess_shipped = _redeem(code, member_id)

    if labaccess_shipped:
        try:
            ensure_accessy_labaccess(member_id)
        except Exception as e:
            # The code is redeemed and the access is in the database, so this must not fail the request. The member
            # can add themselves later, and the daily sync fixes the rest. Only the type is logged: the text of an
            # Accessy error can hold the response, with the member's name and phone number.
            logger.warning(
                f"failed to ensure accessy labaccess after gift code redemption, member {member_id}: {type(e).__name__}"
            )
    return gift_code


@nested_atomic
def _redeem(code: str, member_id: int) -> tuple[GiftCode, bool]:
    """Returns the redeemed code and whether the package's lab access was added, which is when Accessy needs updating."""
    # The member row is locked before the code row, always in that order. Two redemptions by the same member then
    # run one after the other, and the second one adds its days after the first one's. A removed member can still hold
    # a valid token, and is refused like a member that does not exist. A member who is signing up has `deleted_at` set
    # too, and is let through: the order activates them.
    locked_member_id = db_session.execute(
        select(Member.member_id)
        .where(Member.member_id == member_id, or_(Member.deleted_at.is_(None), Member.pending_activation.is_(True)))
        .with_for_update()
    ).scalar_one_or_none()
    if locked_member_id is None:
        raise NotFound(message=f"Could not find member with id {member_id}.")

    gift_code = find_gift_code(code, lock=True)
    if gift_code is None:
        raise GiftCodeNotFound()

    member = db_session.get(Member, member_id)
    assert member is not None
    product = db_session.get(Product, gift_code.product_id)
    assert product is not None

    refusal = refusal_for(gift_code, product, member, stockholm_today(), lock_actions=True)
    if refusal is not None:
        raise GiftCodeRefused(refusal)

    transaction = add_transaction_to_db(
        member_id=member_id,
        total_amount=Decimal("0.00"),
        contents=[TransactionContent(product_id=product.id, count=1, amount=Decimal("0.00"))],
    )

    gift_code.status = GiftCode.Status.redeemed
    gift_code.redeemed_by_member_id = member_id
    gift_code.redeemed_at = utc_now()
    gift_code.redeemed_transaction_id = transaction.id
    db_session.flush()

    complete_paid_transaction(transaction, skip_ensure_accessy=True)
    labaccess_shipped = (
        db_session.query(TransactionAction.id)
        .join(TransactionContent, TransactionAction.content_id == TransactionContent.id)
        .filter(
            TransactionContent.transaction_id == transaction.id,
            TransactionAction.action_type == ProductAction.ADD_LABACCESS_DAYS,
            TransactionAction.status == TransactionAction.Status.completed,
        )
        .first()
        is not None
    )
    return gift_code, labaccess_shipped
