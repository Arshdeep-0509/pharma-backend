from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, lazyload

from app.database import get_db
from app.identity import normalize_phone
from app.models import Bill, Patient, PhysioSlot
from app.pagination import paginate
from app.patients import delete_unused, patient_number, save_details
from app.schemas import PatientDetails, PatientIn, PatientMatch, PatientPage
from app.security import MANAGER_ROLES, require_roles

router = APIRouter(prefix="/api/patients", tags=["patients"])
managers_only = [Depends(require_roles(*MANAGER_ROLES))]


@router.get("/lookup", response_model=list[PatientMatch])
def lookup(phone: str = Query(max_length=20), db: Session = Depends(get_db)):
    """Patients registered with a phone number. Needs the whole number, so the patient records
    can't be browsed from here."""
    try:
        phone = normalize_phone(phone)
    except ValueError:
        return []
    return db.scalars(select(Patient).where(Patient.phone == phone).order_by(Patient.id)).all()


def _patient(db: Session, patient_id: int) -> Patient:
    patient = db.get(Patient, patient_id)
    if patient is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Patient not found")
    return patient


def _details(db: Session, p: Patient) -> dict:
    bills = db.execute(
        select(Bill.id, Bill.created_at, Bill.doctor_name, Bill.payment_mode, Bill.total)
        .where(Bill.patient_id == p.id)
        .order_by(Bill.id.desc())
    ).all()
    return {
        "id": p.id, "name": p.name, "phone": p.phone, "age": p.age, "gender": p.gender,
        "source": p.source, "created_at": p.created_at, "bills": bills, "slots": p.slots,
    }


@router.get("", response_model=PatientPage, dependencies=managers_only)
def list_patients(
    q: str = Query("", max_length=200),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100, alias="pageSize"),
    db: Session = Depends(get_db),
):
    """Every patient of the hospital, newest first. `q` matches patient ID, name or phone."""
    query = select(Patient).options(lazyload(Patient.slots))  # only counted here
    if q := q.strip():
        matches = [c.icontains(q, autoescape=True) for c in (Patient.name, Patient.phone)]
        if number := patient_number(q):
            matches.append(Patient.id == number)
        query = query.where(or_(*matches))
    result = paginate(db, query, Patient.id, page, page_size)

    ids = [p.id for p in result["items"]]

    def counts(column) -> dict[int, int]:
        rows = db.execute(select(column, func.count()).where(column.in_(ids)).group_by(column))
        return {patient_id: n for patient_id, n in rows}

    bills, slots = counts(Bill.patient_id), counts(PhysioSlot.patient_id)
    rows = [
        {
            "id": p.id, "name": p.name, "phone": p.phone, "age": p.age, "gender": p.gender,
            "source": p.source, "created_at": p.created_at,
            "bill_count": bills.get(p.id, 0), "slot_count": slots.get(p.id, 0),
        }
        for p in result["items"]
    ]
    return {**result, "items": rows}


@router.get("/{patient_id}", response_model=PatientDetails, dependencies=managers_only)
def get_patient(patient_id: int, db: Session = Depends(get_db)):
    """One patient with their bills and physiotherapy."""
    return _details(db, _patient(db, patient_id))


@router.put("/{patient_id}", response_model=PatientDetails, dependencies=managers_only)
def update_patient(patient_id: int, data: PatientIn, db: Session = Depends(get_db)):
    patient = _patient(db, patient_id)
    save_details(db, patient, data)
    return _details(db, patient)


@router.delete("/{patient_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=managers_only)
def delete_patient(patient_id: int, db: Session = Depends(get_db)):
    """Only for a patient without slots or bills."""
    delete_unused(db, _patient(db, patient_id))
