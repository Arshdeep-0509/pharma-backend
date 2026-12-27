"""The hospital's patient records, shared by billing and physiotherapy."""

import re
from datetime import datetime

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.identity import normalize_phone
from app.models import Bill, Patient, PhysioSlot
from app.schemas import PatientIn


def name_key(name: str) -> str:
    return " ".join(name.lower().split())


def patient_number(q: str) -> int | None:
    """"DPL-00042", "dpl42" and "42" are all patient 42."""
    match = re.fullmatch(r"(?:DPL-?)?0*(\d{1,9})", q.strip(), re.IGNORECASE)
    return int(match[1]) if match else None


def require_identity(name: str | None, phone: str | None) -> str:
    """Checks a bill names its patient; returns the phone as 10 digits."""
    if not name:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Enter the patient's name")
    if not phone:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Enter the patient's phone number")
    try:
        return normalize_phone(phone)
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e))


def find_patient(db: Session, name: str, phone: str) -> Patient | None:
    return db.scalar(select(Patient).where(Patient.phone == phone, Patient.name_key == name_key(name)))


def find_or_create(
    db: Session,
    *,
    name: str,
    phone: str,
    age: int | None,
    gender: str | None,
    source: str,
    created_at: datetime | None = None,
) -> Patient:
    """The patient with this phone and name, registered now if new. For a known patient only
    missing details are filled in; nothing already recorded is overwritten."""
    patient = find_patient(db, name, phone)
    if patient is None:
        patient = Patient(
            name=" ".join(name.split()), name_key=name_key(name), phone=phone, age=age, gender=gender, source=source
        )
        if created_at is not None:
            patient.created_at = created_at
        try:
            with db.begin_nested():
                db.add(patient)
            return patient
        except IntegrityError:
            # Another counter registered the same patient a moment ago: use that record.
            patient = find_patient(db, name, phone)
            if patient is None:
                raise
    if patient.age is None:
        patient.age = age
    if patient.gender is None:
        patient.gender = gender
    return patient


def save_details(db: Session, patient: Patient, data: PatientIn) -> None:
    """Correct a patient's details and commit. Bills keep what was printed on them."""
    patient.name, patient.name_key = " ".join(data.name.split()), name_key(data.name)
    patient.phone, patient.age, patient.gender = data.phone, data.age, data.gender
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Another patient is already registered with this name and phone number"
        )


def delete_unused(db: Session, patient: Patient) -> None:
    """Delete a patient who has no slots or bills, and commit."""
    in_use = HTTPException(status.HTTP_409_CONFLICT, "This patient has slots or bills, so it can't be deleted")
    if patient.slots or db.scalar(select(Bill.id).where(Bill.patient_id == patient.id).limit(1)):
        raise in_use
    db.delete(patient)
    try:
        db.commit()
    except IntegrityError:  # a bill or slot was added a moment ago
        db.rollback()
        raise in_use


def _only_on(db: Session, patient: Patient, bill: Bill) -> bool:
    """Whether this bill is all the hospital has on the patient."""
    others = db.scalar(
        select(func.count()).select_from(Bill).where(Bill.patient_id == patient.id, Bill.id != bill.id)
    )
    slots = db.scalar(select(func.count()).select_from(PhysioSlot).where(PhysioSlot.patient_id == patient.id))
    return patient.source == "billing" and not others and not slots


def link_bill(db: Session, bill: Bill) -> None:
    """Points a bill at its patient, following corrections to the name or phone."""
    if not bill.patient_phone or not bill.customer_name:
        return
    try:
        phone = normalize_phone(bill.patient_phone)
    except ValueError:
        return  # an old bill with an unusable number

    current = db.get(Patient, bill.patient_id) if bill.patient_id else None
    if current and (current.phone, current.name_key) != (phone, name_key(bill.customer_name)):
        if find_patient(db, bill.customer_name, phone) is None and _only_on(db, current, bill):
            # A typo fixed on the patient's only bill: correct the record and keep its ID.
            current.name = " ".join(bill.customer_name.split())
            current.name_key = name_key(bill.customer_name)
            current.phone = phone
            current.age = bill.patient_age
            current.gender = bill.patient_gender
            return
    patient = find_or_create(
        db,
        name=bill.customer_name,
        phone=phone,
        age=bill.patient_age,
        gender=bill.patient_gender,
        source="billing",
        created_at=bill.created_at,
    )
    bill.patient_id = patient.id


def link_existing_bills(db: Session) -> None:
    """Registers the patients of bills that have a phone number but no patient yet. Nothing on
    the bill changes except the link."""
    for bill in db.scalars(
        select(Bill)
        .where(Bill.patient_id.is_(None), Bill.patient_phone.is_not(None), Bill.customer_name.is_not(None))
        .order_by(Bill.id)
    ).all():
        link_bill(db, bill)
