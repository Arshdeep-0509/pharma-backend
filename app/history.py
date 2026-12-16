"""Records who changed a medicine batch, and what it was before and after."""

from sqlalchemy.orm import Session

from app.models import Medicine, StockHistory, User

FIELDS = ("name", "batch_no", "expiry_date", "price", "quantity")


def snapshot(medicine: Medicine) -> dict:
    """The tracked values as plain JSON types."""
    return {
        "name": medicine.name,
        "batch_no": medicine.batch_no,
        "expiry_date": medicine.expiry_date.isoformat(),
        "price": float(medicine.price),
        "quantity": medicine.quantity,
    }


def record_change(
    db: Session,
    user: User,
    action: str,
    medicine: Medicine,
    old: dict | None,
    new: dict | None,
    bill_id: int | None = None,
) -> None:
    """Add a history row to the caller's transaction, so it is saved only if the change is.
    `old` is None for a new medicine and `new` is None for a deleted one."""
    before, after = old or {}, new or {}
    changes = [
        {"field": f, "old": before.get(f), "new": after.get(f)}
        for f in FIELDS
        if before.get(f) != after.get(f)
    ]
    if not changes:
        return  # saved without changing anything
    db.add(
        StockHistory(
            medicine_id=medicine.id,
            medicine_name=medicine.name,
            batch_no=medicine.batch_no,
            action=action,
            changes=changes,
            bill_id=bill_id,
            user_id=user.id,
            user_name=user.full_name,
            user_login=user.username,
        )
    )
