"""Bill edit requests and the notifications they create."""

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import BillEditRequest, Notification, User
from app.realtime import Message
from app.schemas import EditRequestOut, NotificationOut
from app.security import MANAGER_ROLES

APPROVAL_HOURS = 24
IST = timezone(timedelta(hours=5, minutes=30))


def utcnow() -> datetime:
    return datetime.now(UTC)


def aware(dt: datetime) -> datetime:
    """SQLite (tests) returns naive UTC datetimes; PostgreSQL returns aware ones."""
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def bill_no(bill_id: int) -> str:
    return f"INV-{bill_id:05d}"


def ist_time(dt: datetime) -> str:
    return aware(dt).astimezone(IST).strftime("%d %b, %I:%M %p").replace(" 0", " ")


def approver_ids(db: Session) -> list[int]:
    """Every active admin and developer receives edit requests."""
    return list(
        db.scalars(select(User.id).where(User.role.in_(MANAGER_ROLES), User.is_active.is_(True)))
    )


def notify(
    db: Session,
    user_ids: Iterable[int],
    kind: str,
    title: str,
    message: str,
    request: BillEditRequest | None = None,
) -> list[Notification]:
    notes = [
        Notification(
            user_id=uid,
            kind=kind,
            title=title,
            message=message,
            request_id=request.id if request else None,
            bill_id=request.bill_id if request else None,
            created_at=utcnow(),
        )
        for uid in dict.fromkeys(user_ids)
    ]
    db.add_all(notes)
    return notes


def notification_messages(notes: list[Notification]) -> list[Message]:
    """Payloads for notifications that have been flushed (they need their ids)."""
    return [
        (n.user_id, {"type": "notification", "notification": NotificationOut.model_validate(n).model_dump(mode="json", by_alias=True)})
        for n in notes
    ]


def request_messages(db: Session, request: BillEditRequest) -> list[Message]:
    """Tell the requester and every approver that a request changed, so open lists update."""
    payload = {"type": "edit_request", "request": EditRequestOut.model_validate(request).model_dump(mode="json", by_alias=True)}
    return [(uid, payload) for uid in dict.fromkeys([request.requested_by_id, *approver_ids(db)])]


def is_live(request: BillEditRequest, now: datetime | None = None) -> bool:
    """Pending, or approved and not yet expired: the bill can't get another request."""
    if request.status == "pending":
        return True
    return request.status == "approved" and aware(request.expires_at) > (now or utcnow())


def end_requests(db: Session, requests: list[BillEditRequest], status: str, title: str, message: str) -> list[Message]:
    """Close requests (expired or cancelled) and tell their requesters. Caller commits, then
    publishes the returned messages."""
    messages, notes = [], []
    for r in requests:
        r.status = status
        notes += notify(db, [r.requested_by_id], f"edit_request_{status}", title.format(bill=bill_no(r.bill_id)), message, r)
    db.flush()
    messages += notification_messages(notes)
    for r in requests:
        messages += request_messages(db, r)
    return messages


def expire_due(db: Session) -> list[Message]:
    """Mark approvals older than 24 hours as expired. Caller commits, then publishes."""
    now = utcnow()
    due = [
        r
        for r in db.scalars(select(BillEditRequest).where(BillEditRequest.status == "approved").with_for_update())
        if aware(r.expires_at) <= now
    ]
    if not due:
        return []
    return end_requests(
        db, due, "expired", "Edit approval expired for {bill}",
        f"The approval wasn't used within {APPROVAL_HOURS} hours. Send a new request if you still need to edit the bill.",
    )
