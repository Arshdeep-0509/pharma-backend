from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Bill, BillEditRequest, User
from app.notifications import (
    APPROVAL_HOURS,
    approver_ids,
    bill_no,
    expire_due,
    ist_time,
    is_live,
    notification_messages,
    notify,
    request_messages,
    utcnow,
)
from app.realtime import hub
from app.schemas import DecisionIn, EditRequestIn, EditRequestOut, EditRequestStatus
from app.security import MANAGER_ROLES, require_permission, require_roles

router = APIRouter(prefix="/api/bill-edit-requests", tags=["bill edit requests"])

billing_user = require_permission("billing")
approver = require_roles(*MANAGER_ROLES)


@router.get("", response_model=list[EditRequestOut])
def list_requests(
    status_: EditRequestStatus | None = Query(None, alias="status"),
    user: User = Depends(billing_user),
    db: Session = Depends(get_db),
):
    """Newest first. Admins and developers see every request; everyone else sees their own.
    Pass ?status=pending for the approval queue."""
    if messages := expire_due(db):
        db.commit()
        hub.publish(messages)
    query = select(BillEditRequest).order_by(BillEditRequest.id.desc()).limit(200)
    if user.role not in MANAGER_ROLES:
        query = query.where(BillEditRequest.requested_by_id == user.id)
    if status_:
        query = query.where(BillEditRequest.status == status_)
    return db.scalars(query).all()


@router.post("", response_model=EditRequestOut, status_code=status.HTTP_201_CREATED)
def create_request(data: EditRequestIn, user: User = Depends(billing_user), db: Session = Depends(get_db)):
    """Ask to edit a bill. Every admin and developer is notified straight away."""
    if user.role in MANAGER_ROLES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Admins and developers can edit bills directly")
    # Locking the bill makes two simultaneous requests for it queue up, so only one is created.
    bill = db.get(Bill, data.bill_id, with_for_update=True)
    if bill is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Bill not found")
    existing = db.scalars(
        select(BillEditRequest).where(
            BillEditRequest.bill_id == bill.id, BillEditRequest.status.in_(("pending", "approved"))
        )
    ).all()
    if live := next((r for r in existing if is_live(r)), None):
        who = "you" if live.requested_by_id == user.id else live.requested_by_name
        state = "waiting for approval" if live.status == "pending" else "already approved"
        raise HTTPException(status.HTTP_409_CONFLICT, f"An edit request from {who} for this bill is {state}")

    request = BillEditRequest(
        bill_id=bill.id,
        bill_customer=bill.customer_name,
        bill_total=bill.total,
        reason=data.reason,
        status="pending",
        requested_by_id=user.id,
        requested_by_name=user.full_name,
        requested_by_login=user.username,
        created_at=utcnow(),
    )
    db.add(request)
    db.flush()
    notes = notify(
        db, approver_ids(db), "edit_request_new", f"Edit request for {bill_no(bill.id)}",
        f"{user.full_name} asked to edit bill {bill_no(bill.id)}"
        f"{' for ' + bill.customer_name if bill.customer_name else ''}: {data.reason}",
        request,
    )
    db.flush()
    messages = notification_messages(notes) + request_messages(db, request)
    db.commit()
    hub.publish(messages)
    return request


def _decide(request_id: int, approve: bool, data: DecisionIn, actor: User, db: Session) -> BillEditRequest:
    request = db.get(BillEditRequest, request_id, with_for_update=True)
    if request is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Edit request not found")
    if request.status != "pending":
        by = f" by {request.decided_by_name}" if request.decided_by_name else ""
        raise HTTPException(status.HTTP_409_CONFLICT, f"This request was already {request.status}{by}")

    now = utcnow()
    request.status = "approved" if approve else "rejected"
    request.decided_by_name = actor.full_name
    request.decision_note = data.note or None
    request.decided_at = now
    bill = bill_no(request.bill_id)
    note = f" Note: {data.note}" if data.note else ""
    if approve:
        request.expires_at = now + timedelta(hours=APPROVAL_HOURS)
        title = f"Edit approved for {bill}"
        message = f"{actor.full_name} approved your request. You can edit {bill} until {ist_time(request.expires_at)}.{note}"
    else:
        title = f"Edit rejected for {bill}"
        message = f"{actor.full_name} rejected your request to edit {bill}.{note}"
    notes = notify(db, [request.requested_by_id], f"edit_request_{request.status}", title, message, request)
    db.flush()
    messages = notification_messages(notes) + request_messages(db, request)
    db.commit()
    hub.publish(messages)
    return request


@router.post("/{request_id}/approve", response_model=EditRequestOut)
def approve(request_id: int, data: DecisionIn, actor: User = Depends(approver), db: Session = Depends(get_db)):
    """Admins and developers. Allows one edit by the requester within 24 hours."""
    return _decide(request_id, True, data, actor, db)


@router.post("/{request_id}/reject", response_model=EditRequestOut)
def reject(request_id: int, data: DecisionIn, actor: User = Depends(approver), db: Session = Depends(get_db)):
    """Admins and developers."""
    return _decide(request_id, False, data, actor, db)
