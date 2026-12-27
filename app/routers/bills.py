import re
from collections import Counter
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.history import record_change, snapshot
from app.models import Bill, BillCharge, BillEditRequest, BillItem, BillRevision, Medicine, User
from app.notifications import aware, end_requests, request_messages, utcnow
from app.pagination import paginate
from app.patients import link_bill, patient_number, require_identity
from app.realtime import hub
from app.schemas import BillDeleteOut, BillIn, BillOut, BillPage, BillRevisionOut
from app.security import MANAGER_ROLES, get_current_user, require_roles

router = APIRouter(prefix="/api/bills", tags=["bills"])


@router.get("", response_model=BillPage)
def list_bills(
    q: str = Query("", max_length=200),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100, alias="pageSize"),
    db: Session = Depends(get_db),
):
    """All bills, newest first. `q` matches bill number, patient name, phone or doctor."""
    query = select(Bill)
    if q := q.strip():
        matches = [
            column.icontains(q, autoescape=True)
            for column in (Bill.customer_name, Bill.patient_phone, Bill.doctor_name)
        ]
        # "INV-00042", "inv42" and "42" all find bill 42.
        if number := re.fullmatch(r"(?:INV-?)?0*(\d{1,9})", q, re.IGNORECASE):
            matches.append(Bill.id == int(number[1]))
        if (patient_id := patient_number(q)) and not q.isdigit():
            matches.append(Bill.patient_id == patient_id)
        query = query.where(or_(*matches))
    return paginate(db, query, Bill.id, page, page_size)


@router.get("/{bill_id}", response_model=BillOut)
def get_bill(bill_id: int, db: Session = Depends(get_db)):
    bill = db.get(Bill, bill_id)
    if bill is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Bill not found")
    return bill


@router.get("/{bill_id}/revisions", response_model=list[BillRevisionOut])
def list_revisions(bill_id: int, db: Session = Depends(get_db)):
    """Earlier versions of an edited bill, newest first."""
    return db.scalars(
        select(BillRevision).where(BillRevision.bill_id == bill_id).order_by(BillRevision.revision.desc())
    ).all()


@router.post("", response_model=BillOut, status_code=status.HTTP_201_CREATED)
def create_bill(
    data: BillIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Create a bill and deduct the sold quantities from stock in one transaction. The patient's
    name and phone are required; they are added to the patient records if new."""
    phone = require_identity(data.customer_name, data.patient_phone)
    wanted = Counter()
    for item in data.items:
        wanted[item.medicine_id] += item.quantity

    # Row locks stop two simultaneous bills from overselling the same batch.
    medicines = {
        m.id: m
        for m in db.scalars(
            select(Medicine).where(Medicine.id.in_(wanted)).with_for_update()
        )
    }

    today = date.today()
    errors = []
    for medicine_id, qty in wanted.items():
        m = medicines.get(medicine_id)
        if m is None:
            errors.append(f"Medicine #{medicine_id} no longer exists")
        elif m.expiry_date < today:
            errors.append(f"{m.name} (batch {m.batch_no}) is expired and cannot be sold")
        elif m.quantity < qty:
            errors.append(f"Only {m.quantity} units of {m.name} (batch {m.batch_no}) in stock")
    if not errors:
        subtotal = sum(medicines[i].price * qty for i, qty in wanted.items()) + sum(
            c.price * c.quantity for c in data.charges
        )
        if data.discount > subtotal:
            errors.append(f"The discount (₹{data.discount}) is more than the bill amount (₹{subtotal})")
    if errors:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "; ".join(errors))

    bill = Bill(
        customer_name=data.customer_name or None,
        patient_age=data.patient_age,
        patient_gender=data.patient_gender,
        doctor_name=data.doctor_name or None,
        patient_phone=phone,
        patient_address=data.patient_address or None,
        payment_mode=data.payment_mode,
        discount=data.discount,
        total=0,
    )
    for c in data.charges:
        bill.charges.append(
            BillCharge(category=c.category, description=c.description, price=c.price, quantity=c.quantity)
        )
    before = {m.id: snapshot(m) for m in medicines.values()}
    for medicine_id, qty in wanted.items():
        m = medicines[medicine_id]
        m.quantity -= qty
        bill.items.append(
            BillItem(
                medicine_id=m.id,
                name=m.name,
                batch_no=m.batch_no,
                expiry_date=m.expiry_date,
                price=m.price,
                quantity=qty,
            )
        )
    bill.total = (
        sum(i.price * i.quantity for i in bill.items)
        + sum(c.price * c.quantity for c in bill.charges)
        - data.discount
    )

    db.add(bill)
    link_bill(db, bill)
    db.flush()  # assigns the bill number recorded in the stock history
    for m in medicines.values():
        record_change(db, user, "sold", m, before[m.id], snapshot(m), bill_id=bill.id)
    db.commit()
    db.refresh(bill)
    return bill


@router.put("/{bill_id}", response_model=BillOut)
def update_bill(
    bill_id: int,
    data: BillIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Edit a bill: patient details, medicines, charges, payment mode and discount.

    Admins and developers can edit any bill. Anyone else needs an approved, unused edit request
    of their own for this bill from the last 24 hours; it is used up by this edit.
    Stock moves by the difference: extra units are taken (with the same checks as a new bill),
    removed units go back. Lines already on the bill keep their price; new lines use today's.
    The bill as it was is saved in bill_revisions."""
    bill = db.get(Bill, bill_id, with_for_update=True)
    if bill is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Bill not found")

    # Bills from before phone numbers were required can still be edited without one.
    phone = None
    if data.patient_phone or bill.patient_phone:
        unchanged = data.patient_phone and data.patient_phone == bill.patient_phone
        if unchanged and (data.customer_name or None) == bill.customer_name:
            phone = bill.patient_phone
        else:
            phone = require_identity(data.customer_name, data.patient_phone)

    request = None
    now = utcnow()
    if user.role not in MANAGER_ROLES:
        request = db.scalars(
            select(BillEditRequest)
            .where(
                BillEditRequest.bill_id == bill_id,
                BillEditRequest.requested_by_id == user.id,
                BillEditRequest.status == "approved",
            )
            .order_by(BillEditRequest.id.desc())
            .with_for_update()
        ).first()
        if request is None or aware(request.expires_at) <= now:
            db.rollback()
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Editing this bill needs an approved edit request. Approvals last 24 hours and allow one edit.",
            )

    before_bill = BillOut.model_validate(bill).model_dump(mode="json", by_alias=True)
    total_before = bill.total

    # Lines whose medicine batch was deleted can't be changed; they stay as they are.
    kept = [i for i in bill.items if i.medicine_id is None]
    old_qty, old_line = Counter(), {}
    for i in bill.items:
        if i.medicine_id is not None:
            old_qty[i.medicine_id] += i.quantity
            old_line.setdefault(i.medicine_id, i)
    wanted = Counter()
    for item in data.items:
        wanted[item.medicine_id] += item.quantity

    ids = set(old_qty) | set(wanted)
    medicines = {
        m.id: m for m in db.scalars(select(Medicine).where(Medicine.id.in_(ids)).with_for_update())
    }

    today = date.today()
    errors = []
    for medicine_id, qty in wanted.items():
        extra = qty - old_qty[medicine_id]
        m = medicines.get(medicine_id)
        if m is None:
            errors.append(f"Medicine #{medicine_id} no longer exists")
        elif extra > 0 and m.expiry_date < today:
            errors.append(f"{m.name} (batch {m.batch_no}) is expired and cannot be sold")
        elif extra > m.quantity:
            errors.append(f"Only {m.quantity} more units of {m.name} (batch {m.batch_no}) in stock")

    def price(medicine_id: int):
        line = old_line.get(medicine_id)
        return line.price if line else medicines[medicine_id].price

    if not errors:
        subtotal = (
            sum(price(i) * qty for i, qty in wanted.items())
            + sum(i.price * i.quantity for i in kept)
            + sum(c.price * c.quantity for c in data.charges)
        )
        if data.discount > subtotal:
            errors.append(f"The discount (₹{data.discount}) is more than the bill amount (₹{subtotal})")
    if errors:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "; ".join(errors))

    # Stock: take extra units, return removed ones (also for medicines dropped from the bill).
    stock_before = {i: snapshot(m) for i, m in medicines.items()}
    changed = []
    for medicine_id in ids:
        m = medicines.get(medicine_id)
        delta = wanted[medicine_id] - old_qty[medicine_id]
        if m is not None and delta:
            m.quantity -= delta
            changed.append(m)

    items = []
    for medicine_id, qty in wanted.items():
        line, m = old_line.get(medicine_id), medicines[medicine_id]
        source = line or m  # existing lines keep their sale-time name, batch, expiry and price
        items.append(
            BillItem(
                medicine_id=medicine_id,
                name=source.name,
                batch_no=source.batch_no,
                expiry_date=source.expiry_date,
                price=source.price,
                quantity=qty,
            )
        )
    bill.items = kept + items
    bill.charges = [
        BillCharge(category=c.category, description=c.description, price=c.price, quantity=c.quantity)
        for c in data.charges
    ]
    bill.customer_name = data.customer_name or None
    bill.patient_age = data.patient_age
    bill.patient_gender = data.patient_gender
    bill.doctor_name = data.doctor_name or None
    bill.patient_phone = phone
    bill.patient_address = data.patient_address or None
    bill.payment_mode = data.payment_mode
    bill.discount = data.discount
    bill.total = (
        sum(i.price * i.quantity for i in bill.items)
        + sum(c.price * c.quantity for c in bill.charges)
        - data.discount
    )
    link_bill(db, bill)
    bill.edit_count = (bill.edit_count or 0) + 1
    bill.edited_at = now

    db.add(
        BillRevision(
            bill_id=bill.id,
            revision=bill.edit_count,
            snapshot=before_bill,
            total_before=total_before,
            total_after=bill.total,
            edited_by_id=user.id,
            edited_by_name=user.full_name,
            edited_by_login=user.username,
            request_id=request.id if request else None,
            created_at=now,
        )
    )
    for m in changed:
        record_change(db, user, "bill_edited", m, stock_before[m.id], snapshot(m), bill_id=bill.id)

    messages = []
    if request is not None:
        request.status = "used"
        request.used_at = now
        db.flush()
        messages = request_messages(db, request)
    db.commit()
    db.refresh(bill)
    hub.publish(messages)
    return bill


@router.delete(
    "/{bill_id}",
    response_model=BillDeleteOut,
    dependencies=[Depends(require_roles("developer", "admin"))],
)
def delete_bill(
    bill_id: int,
    restock: bool = True,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a bill (admins and developers only). With restock=true (the default) the sold
    quantities go back into stock, undoing what create_bill deducted, in the same transaction."""
    bill = db.get(Bill, bill_id)
    if bill is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Bill not found")

    restocked = skipped = 0
    if restock:
        returned = Counter()
        for item in bill.items:
            if item.medicine_id is None:
                skipped += 1  # the medicine batch was deleted after the sale
            else:
                returned[item.medicine_id] += item.quantity
        medicines = {
            m.id: m
            for m in db.scalars(select(Medicine).where(Medicine.id.in_(returned)).with_for_update())
        }
        for medicine_id, qty in returned.items():
            m = medicines[medicine_id]
            old = snapshot(m)
            m.quantity += qty
            record_change(db, user, "bill_deleted", m, old, snapshot(m), bill_id=bill_id)
            restocked += qty

    # Open edit requests for the bill can't be used any more; tell their requesters.
    open_requests = db.scalars(
        select(BillEditRequest)
        .where(BillEditRequest.bill_id == bill_id, BillEditRequest.status.in_(("pending", "approved")))
        .with_for_update()
    ).all()
    messages = end_requests(
        db, list(open_requests), "cancelled", "Edit request cancelled for {bill}",
        f"The bill was deleted by {user.full_name}, so it can no longer be edited.",
    ) if open_requests else []

    db.delete(bill)
    db.commit()
    hub.publish(messages)
    return BillDeleteOut(id=bill_id, restocked_units=restocked, skipped_lines=skipped)
