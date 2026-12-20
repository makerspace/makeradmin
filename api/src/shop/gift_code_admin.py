"""
What an admin does with gift codes: list and search them, cancel one, and two reports.

A gift code is never written to a log line or an error message here. The refusals say what is wrong with the code
without repeating it, and a code is never sent in the address of a request: the access log writes the address. The
list is searched with a POST body.

Only members and the test service user may use these routes. The other service accounts, such as the door access
program, can read orders but have no use for the codes, which grant access.

Times in the database are UTC. A day, such as the last day a code is valid or the date of a report, is a day in the
makerspace's time zone.
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from functools import wraps
from math import ceil
from typing import Any, Callable, Optional

from core.service_users import TEST_SERVICE_USER_ID
from flask import g, request
from i18n.locales import translate
from membership.models import Member
from service.api_definition import BAD_VALUE, REQUIRED, Arg
from service.config import get_makerspace_local_timezone
from service.db import db_session
from service.entity import ASC, DESC, Entity
from service.error import (
    GENERIC_500_ERROR_MESSAGE,
    BadRequest,
    Forbidden,
    InternalServerError,
    NotFound,
    UnprocessableEntity,
)
from service.logging import logger
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

from shop.models import (
    GiftCode,
    Product,
    ProductAction,
    TransactionAction,
    TransactionContent,
    normalise_gift_code,
)

MAX_CANCEL_NOTE_LENGTH = 1000

# Members who redeemed codes worth more lab access than this in the last 12 months are listed for the board.
LAB_ACCESS_LIMIT_DAYS = 365

# What the client can tell apart without reading the message.
GIFT_CODE_REDEEMED = "redeemed"
GIFT_CODE_CANCELLED = "cancelled"
GIFT_CODE_EXPIRED = "expired"

redeemer = aliased(Member)
canceller = aliased(Member)


def utc_now() -> datetime:
    """
    The time as the database stores it, UTC and whole seconds. MySQL rounds a fraction of a second to the nearest
    second when it stores it, and a time just before midnight would end up on the next day.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def local_today() -> date:
    return datetime.now(get_makerspace_local_timezone()).date()


def local_midnight_as_utc(day: date) -> datetime:
    """The start of the day in the makerspace's time zone, as the naive UTC time the database stores."""
    local = datetime.combine(day, time.min, tzinfo=get_makerspace_local_timezone())
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def one_year_before(day: date) -> date:
    try:
        return day.replace(year=day.year - 1)
    except ValueError:  # 29 February
        return day.replace(year=day.year - 1, day=28)


def is_expired(gift_code: GiftCode) -> bool:
    """`valid_until` is the last day the code can be redeemed."""
    return gift_code.valid_until < local_today()


def text_only(value: Any) -> str:
    """A string. `Arg(str)` would turn a number, a list or an object into text and accept it."""
    if not isinstance(value, str):
        raise ValueError("Must be text.")
    return value


def one_of(*allowed: str) -> Callable[[Any], str]:
    """
    One of the strings in `allowed`. The shared `Enum` repeats a value that is not allowed in its error, and the error
    goes back in the response. Here a value may be a code that was pasted into the wrong field.
    """

    def convert(value: Any) -> str:
        if not isinstance(value, str) or value not in allowed:
            raise ValueError("Not one of the allowed values.")
        return value

    return convert


def whole_number(minimum: int) -> Callable[[Any], int]:
    """A whole number of `minimum` or more, without repeating what was sent in the error, as `one_of`."""

    def convert(value: Any) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ValueError("Must be a whole number.") from None
        if number < minimum:
            raise ValueError(f"Must be {minimum} or more.")
        return number

    return convert


def iso_day(value: Any) -> date:
    """A date written as YYYY-MM-DD, without repeating what was sent in the error, as `one_of`."""
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("Must be a date written as YYYY-MM-DD.") from None


def admin_users_only(view: Callable[..., Any]) -> Callable[..., Any]:
    """Refuse every service account but the test user. A member is let through, and the route checks the permission."""

    @wraps(view)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if g.user_id is None or (g.user_id < 0 and g.user_id != TEST_SERVICE_USER_ID):
            raise Forbidden("Service accounts cannot use the gift code routes.", what="service_account")
        return view(*args, **kwargs)

    return wrapper


def never_in_the_address(view: Callable[..., Any]) -> Callable[..., Any]:
    """Refuse a request that has a query string, which is where a code typed into a search would end up in the log."""

    @wraps(view)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if request.args:
            raise BadRequest("Send the search in the body of the request, not in the address.", what="query_string")
        return view(*args, **kwargs)

    return wrapper


def money(value: Any) -> Decimal:
    """An exact amount, also from a float."""
    return Decimal(str(value)).quantize(Decimal("0.01"))


def gift_codes_with_names() -> Any:
    """A query for gift codes with the name of the package and of the members who redeemed or cancelled them."""
    return (
        db_session.query(
            GiftCode,
            Product.name.label("product_name"),
            redeemer.member_number.label("redeemed_by_member_number"),
            redeemer.firstname.label("redeemed_by_firstname"),
            redeemer.lastname.label("redeemed_by_lastname"),
            canceller.firstname.label("cancelled_by_firstname"),
            canceller.lastname.label("cancelled_by_lastname"),
        )
        .join(Product, Product.id == GiftCode.product_id)
        .outerjoin(redeemer, redeemer.member_id == GiftCode.redeemed_by_member_id)
        .outerjoin(canceller, canceller.member_id == GiftCode.cancelled_by_member_id)
    )


class GiftCodeEntity(Entity):
    """Gift codes as admins see them, read only. Cancelling is `cancel_gift_code`."""

    def row_to_obj(self, row: Any) -> dict[str, Any]:
        obj = self.to_obj(row.GiftCode)
        obj["expired"] = row.GiftCode.status == GiftCode.Status.active and is_expired(row.GiftCode)
        for name in (
            "product_name",
            "redeemed_by_member_number",
            "redeemed_by_firstname",
            "redeemed_by_lastname",
            "cancelled_by_firstname",
            "cancelled_by_lastname",
        ):
            obj[name] = getattr(row, name)
        return obj

    def list(
        self,
        sort_by=Arg(text_only, required=False),
        sort_order=Arg(one_of(DESC, ASC), required=False),
        search: str = Arg(text_only, required=False),
        status=Arg(one_of(*[s.value for s in GiftCode.Status]), required=False),
        page_size=Arg(whole_number(0), required=False),
        page=Arg(whole_number(1), required=False),
    ):
        """
        Newest first. Every word of `search` has to match the code (typed in any case, with or without hyphens and
        spaces), the name of the buyer, giver or receiver, or the buyer's email. The arguments come in the body of a
        POST, so that a code typed into the search is not written to the access log.
        """
        query = gift_codes_with_names()

        if status is not None:
            query = query.filter(GiftCode.status == GiftCode.Status(status))

        for term in (search or "").split():
            matches = [
                GiftCode.buyer_name.contains(term, autoescape=True),
                GiftCode.giver_name.contains(term, autoescape=True),
                GiftCode.receiver_name.contains(term, autoescape=True),
                GiftCode.buyer_email.contains(term, autoescape=True),
            ]
            code_part = normalise_gift_code(term)
            if code_part:
                matches.append(GiftCode.code.contains(code_part, autoescape=True))
            query = query.filter(or_(*matches))

        sort_column = sort_by or self.default_sort_column
        sort_order = sort_order or self.default_sort_order
        try:
            column = self.columns[sort_column]
        except KeyError:
            # What was sent is not repeated: it may be a code that was pasted into the wrong field.
            raise UnprocessableEntity("Can't sort on that column.", fields="sort_by", what=BAD_VALUE)
        descending = sort_order == DESC
        query = query.order_by(
            column.desc() if descending else column.asc(), GiftCode.id.desc() if descending else GiftCode.id.asc()
        )

        page_size = 25 if page_size is None else page_size
        page = page or 1
        try:
            count = query.count()
            if page_size:
                query = query.limit(page_size).offset((page - 1) * page_size)
            rows = query.all()
        except SQLAlchemyError as e:
            # The error handler for a database error logs the statement with its bound values, which are the search
            # terms, and a term may be a code. Log what went wrong without them, and raise an error that has none.
            reason = type(getattr(e, "orig", None)).__name__
            logger.error(f"error when searching gift codes: {type(e).__name__} caused by {reason}")
            raise InternalServerError(GENERIC_500_ERROR_MESSAGE) from None

        return dict(
            total=count,
            page=page,
            page_size=page_size,
            last_page=max(1, ceil(count / page_size)) if page_size else 1,
            data=[self.row_to_obj(row) for row in rows],
        )

    def read(self, entity_id):
        row = gift_codes_with_names().filter(GiftCode.id == entity_id).one_or_none()
        if row is None:
            raise NotFound("Could not find any entity with specified parameters.")
        return self.row_to_obj(row)


gift_code_entity = GiftCodeEntity(GiftCode, default_sort_column="created_at", default_sort_order=DESC)


def cancel_gift_code(gift_code_id: int, note: str, cancelled_by_member_id: Optional[int]) -> dict[str, Any]:
    """
    Cancel a code that is active and has not expired. The code is locked until the transaction ends and its status is
    checked after the lock is taken, so a redemption or another cancel that runs at the same time either finishes
    first, and this one is refused, or waits for this one.

    A note that was already on the code (written when it was created) stays, and the reason for the cancellation is
    added after it.
    """
    note = note.strip()
    if not note:
        raise UnprocessableEntity(
            translate("gift_code_admin:errors.cancel_note_required"), fields="note", what=REQUIRED
        )
    if len(note) > MAX_CANCEL_NOTE_LENGTH:
        raise UnprocessableEntity(
            translate("gift_code_admin:errors.cancel_note_too_long", max=MAX_CANCEL_NOTE_LENGTH),
            fields="note",
            what=BAD_VALUE,
        )

    gift_code = (
        db_session.query(GiftCode)
        .filter(GiftCode.id == gift_code_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if gift_code is None:
        raise NotFound("Could not find any entity with specified parameters.")

    if gift_code.status == GiftCode.Status.redeemed:
        raise UnprocessableEntity(translate("gift_code_admin:errors.cancel_redeemed"), what=GIFT_CODE_REDEEMED)
    if gift_code.status == GiftCode.Status.cancelled:
        raise UnprocessableEntity(translate("gift_code_admin:errors.cancel_cancelled"), what=GIFT_CODE_CANCELLED)
    if is_expired(gift_code):
        raise UnprocessableEntity(translate("gift_code_admin:errors.cancel_expired"), what=GIFT_CODE_EXPIRED)

    gift_code.status = GiftCode.Status.cancelled
    gift_code.cancelled_by_member_id = cancelled_by_member_id
    gift_code.cancelled_at = utc_now()
    gift_code.note = f"{gift_code.note}\n\n{note}" if gift_code.note else note
    db_session.flush()

    return gift_code_entity.read(gift_code_id)


def unused_group(rows: list[Any]) -> dict[str, Any]:
    """The report has no use for the note, which may name a person, so it is not sent."""
    codes = [gift_code_entity.row_to_obj(row) for row in rows]
    for code in codes:
        del code["note"]
    return dict(
        count=len(rows),
        total_price_paid=str(sum((money(row.GiftCode.price_paid) for row in rows), Decimal("0.00"))),
        codes=codes,
    )


def unused_on_date(day: date) -> dict[str, Any]:
    """
    The codes that were unused at the end of `day`, split into those that could still be redeemed on that day
    (`valid_until` on or after it) and those that had expired. A code counts if it existed by then and was neither
    redeemed nor cancelled by then. A code that is marked redeemed or cancelled without a time, as one imported from
    before the register, is not counted.
    """
    end_of_day = local_midnight_as_utc(day + timedelta(days=1))
    rows = (
        gift_codes_with_names()
        .filter(GiftCode.created_at < end_of_day)
        .filter(
            or_(
                GiftCode.status == GiftCode.Status.active,
                and_(GiftCode.status == GiftCode.Status.redeemed, GiftCode.redeemed_at >= end_of_day),
                and_(GiftCode.status == GiftCode.Status.cancelled, GiftCode.cancelled_at >= end_of_day),
            )
        )
        .order_by(GiftCode.valid_until, GiftCode.id)
        .all()
    )
    return dict(
        date=day.isoformat(),
        valid=unused_group([row for row in rows if row.GiftCode.valid_until >= day]),
        expired=unused_group([row for row in rows if row.GiftCode.valid_until < day]),
    )


def members_over_lab_access_limit(today: Optional[date] = None, now: Optional[datetime] = None) -> dict[str, Any]:
    """
    The members whose redeemed gift codes gave more than `LAB_ACCESS_LIMIT_DAYS` days of lab access in the last 12
    months. The days are the ones on the order the redemption made, which were copied from the package when the code
    was redeemed, so a later change to the package does not change the past. A redeemed code that has no order, because
    the order was removed, is not counted. This only reports: redeeming is not refused.
    """
    since = one_year_before(today or local_today())
    days = func.sum(TransactionAction.value)
    rows = (
        db_session.query(
            Member.member_id,
            Member.member_number,
            Member.firstname,
            Member.lastname,
            days.label("lab_access_days"),
            func.count(func.distinct(GiftCode.id)).label("gift_code_count"),
        )
        .join(GiftCode, GiftCode.redeemed_by_member_id == Member.member_id)
        .join(TransactionContent, TransactionContent.transaction_id == GiftCode.redeemed_transaction_id)
        .join(TransactionAction, TransactionAction.content_id == TransactionContent.id)
        .filter(
            GiftCode.status == GiftCode.Status.redeemed,
            GiftCode.redeemed_at >= local_midnight_as_utc(since),
            GiftCode.redeemed_at <= (now or datetime.now(timezone.utc).replace(tzinfo=None)),
            TransactionAction.action_type == ProductAction.ADD_LABACCESS_DAYS,
            TransactionAction.status != TransactionAction.Status.cancelled,
        )
        .group_by(Member.member_id, Member.member_number, Member.firstname, Member.lastname)
        .having(days > LAB_ACCESS_LIMIT_DAYS)
        .order_by(days.desc(), Member.member_number)
        .all()
    )
    return dict(
        since=since.isoformat(),
        limit_days=LAB_ACCESS_LIMIT_DAYS,
        members=[
            dict(
                member_id=row.member_id,
                member_number=row.member_number,
                firstname=row.firstname,
                lastname=row.lastname,
                lab_access_days=int(row.lab_access_days),
                gift_code_count=row.gift_code_count,
            )
            for row in rows
        ],
    )
