from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.identity import normalize_phone
from app.models import Patient
from app.schemas import PatientMatch

router = APIRouter(prefix="/api/patients", tags=["patients"])


@router.get("/lookup", response_model=list[PatientMatch])
def lookup(phone: str = Query(max_length=20), db: Session = Depends(get_db)):
    """Patients registered with a phone number. Needs the whole number, so the patient records
    can't be browsed from here."""
    try:
        phone = normalize_phone(phone)
    except ValueError:
        return []
    return db.scalars(select(Patient).where(Patient.phone == phone).order_by(Patient.id)).all()
