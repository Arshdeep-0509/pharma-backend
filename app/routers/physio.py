from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Bill, Patient, PhysioSession, PhysioSlot, User
from app.notifications import utcnow
from app.pagination import paginate
from app.patients import find_or_create, name_key, patient_number
from app.schemas import (
    PatientIn,
    PhysioPatientCreate,
    PhysioPatientOut,
    PhysioPatientPage,
    PhysioSessionIn,
    PhysioSlotIn,
)
from app.security import MANAGER_ROLES, get_current_user, require_roles

router = APIRouter(prefix="/api/physio", tags=["physiotherapy"])
managers_only = [Depends(require_roles(*MANAGER_ROLES))]

# Patients known only from billing aren't physiotherapy's to see.
_IS_PHYSIO = or_(Patient.source == "physiotherapy", Patient.slots.any())


def _patient(db: Session, patient_id: int) -> Patient:
    patient = db.scalar(select(Patient).where(Patient.id == patient_id, _IS_PHYSIO))
    if patient is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Patient not found")
    return patient


def _slot(db: Session, slot_id: int) -> PhysioSlot:
    # Locked so two people changing the same course can't clash over its sessions.
    slot = db.get(PhysioSlot, slot_id, with_for_update=True)
    if slot is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Slot not found")
    return slot


def _saved(db: Session, patient_id: int) -> Patient:
    db.commit()
    db.expire_all()
    return _patient(db, patient_id)


def _apply(slot: PhysioSlot, data: PhysioSlotIn) -> None:
    slot.start_date = data.start_date
    slot.chief_complaint = data.chief_complaint
    slot.diagnosis = data.diagnosis or None
    slot.examination = data.examination or None
    slot.treatment = data.treatment or None
    slot.charges = data.charges


def _new_slot(data: PhysioSlotIn, patient: Patient, user: User) -> PhysioSlot:
    slot = PhysioSlot(patient_id=patient.id, created_by_name=user.full_name)
    _apply(slot, data)
    # One session a day to begin with; each date can be changed.
    slot.sessions = [
        PhysioSession(number=n + 1, session_date=data.start_date + timedelta(days=n), status="pending")
        for n in range(data.session_count)
    ]
    return slot


@router.get("/patients", response_model=PhysioPatientPage)
def list_patients(
    q: str = Query("", max_length=200),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100, alias="pageSize"),
    db: Session = Depends(get_db),
):
    """Physiotherapy patients, newest first. `q` matches patient ID, name or phone."""
    query = select(Patient).where(_IS_PHYSIO)
    if q := q.strip():
        matches = [c.icontains(q, autoescape=True) for c in (Patient.name, Patient.phone)]
        if number := patient_number(q):
            matches.append(Patient.id == number)
        query = query.where(or_(*matches))
    result = paginate(db, query, Patient.id, page, page_size)
    rows = []
    for p in result["items"]:
        states = [s.status for s in p.slots[-1].sessions] if p.slots else []
        rows.append({
            "id": p.id, "name": p.name, "phone": p.phone, "age": p.age, "gender": p.gender,
            "created_at": p.created_at, "slot_count": len(p.slots), "sessions_total": len(states),
            "sessions_done": states.count("done"), "sessions_pending": states.count("pending"),
        })
    return {**result, "items": rows}


@router.get("/patients/{patient_id}", response_model=PhysioPatientOut)
def get_patient(patient_id: int, db: Session = Depends(get_db)):
    return _patient(db, patient_id)


@router.post("/patients", response_model=PhysioPatientOut, status_code=status.HTTP_201_CREATED)
def create_patient(
    data: PhysioPatientCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Register a patient with their first slot. Someone already registered with this phone and
    name (e.g. by billing) keeps their patient ID and gets the slot added."""
    patient = find_or_create(
        db, name=data.name, phone=data.phone, age=data.age, gender=data.gender, source="physiotherapy"
    )
    db.add(_new_slot(data.slot, patient, user))
    return _saved(db, patient.id)


@router.put("/patients/{patient_id}", response_model=PhysioPatientOut, dependencies=managers_only)
def update_patient(patient_id: int, data: PatientIn, db: Session = Depends(get_db)):
    """Correct a patient's details. Admins and developers only. Bills keep what was printed on them."""
    patient = _patient(db, patient_id)
    patient.name, patient.name_key = " ".join(data.name.split()), name_key(data.name)
    patient.phone, patient.age, patient.gender = data.phone, data.age, data.gender
    try:
        return _saved(db, patient_id)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Another patient is already registered with this name and phone number"
        )


@router.delete("/patients/{patient_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=managers_only)
def delete_patient(patient_id: int, db: Session = Depends(get_db)):
    """Admins and developers only, and only for a patient without slots or bills."""
    patient = _patient(db, patient_id)
    if patient.slots or db.scalar(select(Bill.id).where(Bill.patient_id == patient_id).limit(1)):
        raise HTTPException(status.HTTP_409_CONFLICT, "This patient has slots or bills, so it can't be deleted")
    db.delete(patient)
    try:
        db.commit()
    except IntegrityError:  # a bill or slot was added a moment ago
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "This patient has slots or bills, so it can't be deleted")


@router.post(
    "/patients/{patient_id}/slots", response_model=PhysioPatientOut, status_code=status.HTTP_201_CREATED
)
def add_slot(
    patient_id: int,
    data: PhysioSlotIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    db.add(_new_slot(data, _patient(db, patient_id), user))
    return _saved(db, patient_id)


@router.put("/slots/{slot_id}", response_model=PhysioPatientOut, dependencies=managers_only)
def update_slot(slot_id: int, data: PhysioSlotIn, db: Session = Depends(get_db)):
    """Admins and developers only. More sessions are added after the last one; fewer removes them from the
    end, but never one that was attended, missed or has a report."""
    slot = _slot(db, slot_id)
    extra = slot.sessions[data.session_count:]
    if any(s.status != "pending" or s.report for s in extra):
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Sessions that are done, missed or have a report can't be removed"
        )
    _apply(slot, data)
    for s in extra:
        slot.sessions.remove(s)
    while len(slot.sessions) < data.session_count:
        last = slot.sessions[-1]
        slot.sessions.append(
            PhysioSession(number=last.number + 1, session_date=last.session_date + timedelta(days=1), status="pending")
        )
    return _saved(db, slot.patient_id)


@router.delete("/slots/{slot_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=managers_only)
def delete_slot(slot_id: int, db: Session = Depends(get_db)):
    """Admins and developers only. Removes the slot's sessions and reports too."""
    db.delete(_slot(db, slot_id))
    db.commit()


@router.put("/sessions/{session_id}", response_model=PhysioPatientOut)
def update_session(
    session_id: int,
    data: PhysioSessionIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    session = db.get(PhysioSession, session_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    session.session_date = data.session_date
    session.status = data.status
    session.report = data.report or None
    session.updated_by_name = user.full_name
    session.updated_at = utcnow()
    return _saved(db, session.slot.patient_id)
