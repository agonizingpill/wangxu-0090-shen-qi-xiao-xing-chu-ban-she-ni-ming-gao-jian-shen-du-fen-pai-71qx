"""Reserve one editorial slot; actual replies determine acceptance."""
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, Field

from core.errors import DomainError
from domain import catalog, eligibility

# A reader keeps an open editorial offer for this long. Replies arriving after
# the window can no longer claim the seat.
DEFAULT_OFFER_WINDOW = timedelta(days=3)


class Offer(BaseModel):
    reader: str = Field(pattern=catalog.Code)
    screening: int = Field(gt=0)
    expires_at: datetime | None = None


class Response(BaseModel):
    reader: str = Field(pattern=catalog.Code)
    response_ref: str = Field(pattern=catalog.Code)
    decision: Literal["accepted","declined"]


class Withdrawal(BaseModel):
    note_ref: str = Field(pattern=catalog.Code)


def _normalized_expiry(value):
    if value is None:
        return datetime.now(timezone.utc) + DEFAULT_OFFER_WINDOW
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def open_offer(conn, paper, offer, actor):
    catalog.manuscript(conn,paper,lock=True)
    reader=catalog.reader(conn,offer.reader,lock=True)
    eligibility.require(conn,paper,reader,offer.screening)
    busy=conn.execute("SELECT count(*) AS n FROM invitations WHERE reader=%s AND stage IN('sent','accepted','scheduled')",
                      (offer.reader,)).fetchone()["n"]
    if busy>=reader["capacity"]:
        raise DomainError(409,"Reader has no available editorial seat")
    expires_at=_normalized_expiry(offer.expires_at)
    return conn.execute(
        "INSERT INTO invitations(manuscript,reader,screening,invited_by,expires_at) "
        "VALUES(%s,%s,%s,%s,%s) RETURNING *",
        (paper,offer.reader,offer.screening,actor,expires_at),
    ).fetchone()


def get(conn,ident,*,lock=False):
    row=conn.execute("SELECT * FROM invitations WHERE id=%s"+(" FOR UPDATE" if lock else ""),(ident,)).fetchone()
    if row is None:
        raise DomainError(404,"Blind editorial invitation not found")
    return row


def sweep_expired(conn, now=None):
    """Release still-open offers whose window lapsed. Accepted receipts stay."""
    now = now or datetime.now(timezone.utc)
    return conn.execute(
        "UPDATE invitations SET stage='expired' "
        "WHERE stage='sent' AND expires_at IS NOT NULL AND expires_at < %s RETURNING id, manuscript, reader",
        (now,),
    ).fetchall()


def reply(conn, ident, body):
    invite=get(conn,ident,lock=True)
    if invite["stage"]!="sent" or invite["reader"]!=body.reader:
        raise DomainError(409,"Actual response must come from the invited reader once")
    if invite["expires_at"] is not None and invite["expires_at"] < datetime.now(timezone.utc):
        # A late reply is rejected without touching the seat; sweep_expired (run at
        # the start of every dispatch) releases the still-open offer instead.
        raise DomainError(409,"Invitation window has lapsed; a late reply cannot hold an editorial seat")
    return conn.execute("UPDATE invitations SET stage=%s,response_ref=%s WHERE id=%s RETURNING *",
                        (body.decision,body.response_ref,ident)).fetchone()


def withdraw(conn, ident, body):
    prior = get(conn, ident, lock=True)
    if prior["stage"] not in {"sent", "accepted"}:
        raise DomainError(409,"Only an unscheduled live invitation can be withdrawn")
    return conn.execute(
        "UPDATE invitations SET stage='withdrawn',withdrawal_ref=%s WHERE id=%s RETURNING *",
        (body.note_ref,ident),
    ).fetchone()
