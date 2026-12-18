"""
Look up and redeem gift codes.

A gift code gives a package product. Redeeming it creates a completed 0 kr order for the member, the same way the
admin "gift product" page does, so access is added after the member's current end date and the receipt email is sent.

Nothing here logs, stores or puts the typed code in an exception, because anyone who has the code can redeem it.
Failed attempts are stored with the member and IP address only.
"""

import enum
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo

from membership.models import Member, Span
from service.db import db_session, nested_atomic
from service.error import BadRequest, NotFound

from shop.models import (
    GiftCode,
    GiftCodeAttempt,
    Product,
    ProductAction,
    TransactionContent,
    normalise_gift_code,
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
    return current_time().replace(tzinfo=None)


def check_attempt_limit(member_id: Optional[int], ip_address: str) -> None:
    """Raise GiftCodeRateLimited when the member or the IP address has reached its limit in the last hour."""
    since = utc_now() - FAILED_ATTEMPT_WINDOW

    if member_id is not None:
        member_attempts = (
            db_session.query(GiftCodeAttempt)
            .filter(GiftCodeAttempt.member_id == member_id, GiftCodeAttempt.created_at >= since)
            .count()
        )
        if member_attempts >= MAX_FAILED_ATTEMPTS_PER_MEMBER:
            raise GiftCodeRateLimited()

    ip_attempts = (
        db_session.query(GiftCodeAttempt)
        .filter(GiftCodeAttempt.ip_address == ip_address, GiftCodeAttempt.created_at >= since)
        .count()
    )
    if ip_attempts >= MAX_FAILED_ATTEMPTS_PER_IP_ADDRESS:
        raise GiftCodeRateLimited()


def record_failed_attempt(member_id: Optional[int], ip_address: str) -> None:
    """
    Store a failed attempt and delete the ones older than the retention. This commits, because the caller raises an
    error right after and the attempt has to survive the rollback that follows.
    """
    now = utc_now()
    db_session.query(GiftCodeAttempt).filter(GiftCodeAttempt.created_at < now - FAILED_ATTEMPT_RETENTION).delete()
    db_session.add(GiftCodeAttempt(member_id=member_id, ip_address=ip_address, created_at=now))
    db_session.commit()


def find_gift_code(code: str, lock: bool = False) -> Optional[GiftCode]:
    """
    Find the code that the typed text stands for. With `lock` the row is locked until the transaction ends, so that
    two requests cannot redeem the same code.
    """
    normalised = normalise_gift_code(code)
    query = db_session.query(GiftCode).filter(GiftCode.code == normalised)
    if lock:
        query = query.with_for_update()
    gift_code = query.one_or_none()
    # The database compares with a collation that ignores accents, so a typed code with accents can match a stored
    # one. Only an exact match counts.
    if gift_code is None or gift_code.code != normalised:
        return None
    return gift_code


def has_base_membership(member: Member, today: date) -> bool:
    return any(
        span.type == Span.MEMBERSHIP and span.enddate >= today and span.deleted_at is None for span in member.spans
    )


def refusal_for(
    gift_code: GiftCode, product: Product, member: Optional[Member], today: date
) -> Optional[GiftCodeRefusal]:
    """The reason the code cannot be redeemed, or None. The member is only checked when it is given."""
    if gift_code.status == GiftCode.Status.redeemed:
        return GiftCodeRefusal.redeemed
    if gift_code.status == GiftCode.Status.cancelled:
        return GiftCodeRefusal.cancelled
    if today > gift_code.valid_until:
        return GiftCodeRefusal.expired

    if member is not None:
        action_types = {
            action.action_type
            for action in db_session.query(ProductAction).filter(
                ProductAction.product_id == product.id, ProductAction.deleted_at.is_(None)
            )
        }
        try:
            validate_labaccess_puchase_with_valid_base_membership(
                labaccess_in_cart=ProductAction.ADD_LABACCESS_DAYS in action_types,
                member_has_base_membership=has_base_membership(member, today),
                base_membership_in_cart=ProductAction.ADD_MEMBERSHIP_DAYS in action_types,
            )
        except BadRequest:
            return GiftCodeRefusal.base_membership_required

    return None


def lookup_gift_code(code: str, member_id: Optional[int], ip_address: str) -> GiftCodeLookup:
    """
    Tell what a code gives and whether it can be redeemed by the member (anyone when not logged in). A code that does
    not exist counts as a failed attempt.
    """
    check_attempt_limit(member_id, ip_address)

    gift_code = find_gift_code(code)
    if gift_code is None:
        record_failed_attempt(member_id, ip_address)
        raise GiftCodeNotFound()

    product = db_session.get(Product, gift_code.product_id)
    assert product is not None
    member = db_session.get(Member, member_id) if member_id is not None else None
    return GiftCodeLookup(product=product, refusal=refusal_for(gift_code, product, member, stockholm_today()))


def redeem_gift_code(code: str, member_id: int, ip_address: str) -> GiftCode:
    """
    Give the member the code's package. Raises GiftCodeNotFound (counts as a failed attempt), GiftCodeRefused and
    GiftCodeRateLimited. Everything is committed together or not at all.
    """
    check_attempt_limit(member_id, ip_address)

    try:
        return _redeem(code, member_id)
    except GiftCodeNotFound:
        record_failed_attempt(member_id, ip_address)
        raise


@nested_atomic
def _redeem(code: str, member_id: int) -> GiftCode:
    gift_code = find_gift_code(code, lock=True)
    if gift_code is None:
        raise GiftCodeNotFound()

    member = db_session.get(Member, member_id)
    if member is None:
        raise NotFound(message=f"Could not find member with id {member_id}.")
    product = db_session.get(Product, gift_code.product_id)
    assert product is not None

    refusal = refusal_for(gift_code, product, member, stockholm_today())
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

    complete_paid_transaction(transaction)
    return gift_code
