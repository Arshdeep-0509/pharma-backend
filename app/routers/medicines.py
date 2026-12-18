from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.history import record_change, snapshot
from app.models import Medicine, User
from app.schemas import MedicineIn, MedicineOut
from app.security import require_permission, require_roles

router = APIRouter(prefix="/api/medicines", tags=["medicines"])


def _get_or_404(db: Session, medicine_id: int, lock: bool = False) -> Medicine:
    # Locked when changing, so the old values in the stock history are the true ones.
    medicine = db.get(Medicine, medicine_id, with_for_update=lock or None)
    if medicine is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Medicine not found")
    return medicine


def _commit(
    db: Session, data: MedicineIn, medicine: Medicine, action: str, old: dict | None, user: User
) -> None:
    """Save the medicine and its history entry together."""
    try:
        db.flush()  # assigns the id of a new medicine
        record_change(db, user, action, medicine, old, snapshot(medicine))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Batch {data.batch_no} of {data.name} already exists",
        )


# Billing reads the medicine list to sell from, so stock or billing access can read it.
_can_read = [Depends(require_permission("stock", "billing"))]


@router.get("", response_model=list[MedicineOut], dependencies=_can_read)
def list_medicines(db: Session = Depends(get_db)):
    return db.scalars(select(Medicine).order_by(Medicine.name, Medicine.expiry_date)).all()


@router.get("/{medicine_id}", response_model=MedicineOut, dependencies=_can_read)
def get_medicine(medicine_id: int, db: Session = Depends(get_db)):
    return _get_or_404(db, medicine_id)


@router.post("", response_model=MedicineOut, status_code=status.HTTP_201_CREATED)
def create_medicine(
    data: MedicineIn,
    user: User = Depends(require_permission("stock")),
    db: Session = Depends(get_db),
):
    medicine = Medicine(**data.model_dump())
    db.add(medicine)
    _commit(db, data, medicine, "added", None, user)
    db.refresh(medicine)
    return medicine


@router.put("/{medicine_id}", response_model=MedicineOut)
def update_medicine(
    medicine_id: int,
    data: MedicineIn,
    user: User = Depends(require_permission("stock")),
    db: Session = Depends(get_db),
):
    medicine = _get_or_404(db, medicine_id, lock=True)
    old = snapshot(medicine)
    for field, value in data.model_dump().items():
        setattr(medicine, field, value)
    _commit(db, data, medicine, "edited", old, user)
    db.refresh(medicine)
    return medicine


@router.delete("/{medicine_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_medicine(
    medicine_id: int,
    user: User = Depends(require_roles("developer", "admin")),
    db: Session = Depends(get_db),
):
    """Admins and developers only."""
    medicine = _get_or_404(db, medicine_id, lock=True)
    record_change(db, user, "deleted", medicine, snapshot(medicine), None)
    db.delete(medicine)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
