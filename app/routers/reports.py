from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Bill, BillCharge, BillItem, BillRevision, StockHistory
from app.schemas import DailyReport
from app.security import MANAGER_ROLES, require_roles

# The hospital runs on India time (no daylight saving), so a "day" is midnight to midnight IST.
IST = timezone(timedelta(hours=5, minutes=30))

# Shows who changed stock, like the stock history, so it is for admins and developers.
router = APIRouter(
    prefix="/api/reports",
    tags=["reports"],
    dependencies=[Depends(require_roles(*MANAGER_ROLES))],
)


def _quantity_change(entry: StockHistory) -> int:
    change = next((c for c in entry.changes if c["field"] == "quantity"), None)
    if change is None or change["old"] is None or change["new"] is None:
        return 0
    return change["new"] - change["old"]


@router.get("/daily", response_model=DailyReport)
def daily_report(day: date = Query(alias="date"), db: Session = Depends(get_db)):
    """Bills and stock changes made on one day (India time), with who changed what."""
    if day > datetime.now(IST).date():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "That date is in the future")
    start = datetime.combine(day, time.min, IST)
    end = start + timedelta(days=1)

    # --- Billing ---------------------------------------------------------------------------
    in_day = (Bill.created_at >= start) & (Bill.created_at < end)
    count, total = db.execute(
        select(func.count(), func.coalesce(func.sum(Bill.total), 0)).where(in_day)
    ).one()
    by_mode = db.execute(
        select(Bill.payment_mode, func.count(), func.sum(Bill.total))
        .where(in_day)
        .group_by(Bill.payment_mode)
        .order_by(func.sum(Bill.total).desc())
    ).all()
    amount = func.sum(BillItem.price * BillItem.quantity)
    top = db.execute(
        select(BillItem.name, BillItem.batch_no, func.sum(BillItem.quantity), amount)
        .join(Bill)
        .where(in_day)
        .group_by(BillItem.name, BillItem.batch_no)
        .order_by(func.sum(BillItem.quantity).desc(), BillItem.name)
    ).all()
    charges = db.execute(
        select(BillCharge.category, func.sum(BillCharge.price * BillCharge.quantity))
        .join(Bill)
        .where(in_day)
        .group_by(BillCharge.category)
        .order_by(BillCharge.category)
    ).all()

    # --- Stock changes, with who made them -------------------------------------------------
    entries = db.scalars(
        select(StockHistory)
        .where(StockHistory.created_at >= start, StockHistory.created_at < end)
        .order_by(StockHistory.id)
    ).all()
    new_batches, restocked, edited, deleted = [], [], [], []
    people: dict[int, dict] = {}
    sold_bills: dict[int, set] = defaultdict(set)
    for e in entries:
        person = people.setdefault(
            e.user_id,
            {"user_name": e.user_name, "user_login": e.user_login,
             "added": 0, "restocked": 0, "edited": 0, "deleted": 0, "bills": 0, "units_sold": 0},
        )
        if e.action == "added":
            new_batches.append(e)
            person["added"] += 1
        elif e.action == "edited":
            # More units on an existing batch is new stock arriving; anything else is a correction.
            if _quantity_change(e) > 0:
                restocked.append(e)
                person["restocked"] += 1
            else:
                edited.append(e)
                person["edited"] += 1
        elif e.action == "deleted":
            deleted.append(e)
            person["deleted"] += 1
        elif e.action == "sold":
            person["units_sold"] -= _quantity_change(e)
            if e.bill_id is not None:
                sold_bills[e.user_id].add(e.bill_id)
    for user_id, bills in sold_bills.items():
        people[user_id]["bills"] = len(bills)

    bill_edits = db.scalars(
        select(BillRevision)
        .where(BillRevision.created_at >= start, BillRevision.created_at < end)
        .order_by(BillRevision.id)
    ).all()

    return {
        "date": day,
        "bill_edits": bill_edits,
        "bill_count": count,
        "bill_total": total,
        "units_sold": sum(r[2] for r in top),
        "payment_modes": [{"mode": m, "count": n, "total": t} for m, n, t in by_mode],
        "medicines_sold": [
            {"name": n, "batch_no": b, "units": u, "amount": a} for n, b, u, a in top
        ],
        "charges": [{"category": c, "total": t} for c, t in charges],
        "new_batches": new_batches,
        "restocked": restocked,
        "edited": edited,
        "deleted": deleted,
        "people": sorted(people.values(), key=lambda p: p["user_name"].lower()),
    }
