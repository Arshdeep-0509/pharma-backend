from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    JSON,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    false,
    func,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class Medicine(Base):
    __tablename__ = "medicines"
    __table_args__ = (
        UniqueConstraint("name", "batch_no", name="uq_medicine_name_batch"),
        CheckConstraint("price >= 0", name="ck_medicine_price_non_negative"),
        CheckConstraint("quantity >= 0", name="ck_medicine_quantity_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    batch_no: Mapped[str] = mapped_column(String(50), index=True)
    expiry_date: Mapped[date] = mapped_column(Date, index=True)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    quantity: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Patient(Base):
    """One person, known across the hospital. The number shown to people is DPL-00001 (from `id`).
    Families share phones, so a patient is identified by phone and name together."""

    __tablename__ = "patients"
    __table_args__ = (UniqueConstraint("phone", "name_key", name="uq_patient_phone_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    # The name in lower case with single spaces, so "RAM  Kumar" and "Ram kumar" match.
    name_key: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str] = mapped_column(String(10), index=True)
    age: Mapped[int | None] = mapped_column(Integer)
    gender: Mapped[str | None] = mapped_column(String(10))
    # Where they were first registered: billing or physiotherapy.
    source: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    slots: Mapped[list["PhysioSlot"]] = relationship(
        back_populates="patient", lazy="selectin", order_by="PhysioSlot.id", passive_deletes="all"
    )


class PhysioSlot(Base):
    """A physiotherapy course, e.g. 7 sessions for Rs 1545. `charges` is for the whole course."""

    __tablename__ = "physio_slots"
    __table_args__ = (CheckConstraint("charges >= 0", name="ck_physio_slot_charges_non_negative"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    start_date: Mapped[date] = mapped_column(Date)
    chief_complaint: Mapped[str] = mapped_column(String(2000))
    diagnosis: Mapped[str | None] = mapped_column(String(2000))
    examination: Mapped[str | None] = mapped_column(String(5000))
    treatment: Mapped[str | None] = mapped_column(String(5000))
    charges: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    created_by_name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    patient: Mapped[Patient] = relationship(back_populates="slots")
    sessions: Mapped[list["PhysioSession"]] = relationship(
        back_populates="slot", cascade="all, delete-orphan", lazy="selectin", order_by="PhysioSession.number"
    )


class PhysioSession(Base):
    """One visit of a course, with the report the physiotherapist writes for it."""

    __tablename__ = "physio_sessions"
    __table_args__ = (
        UniqueConstraint("slot_id", "number", name="uq_physio_session_slot_number"),
        CheckConstraint("status IN ('pending', 'done', 'missed')", name="ck_physio_session_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slot_id: Mapped[int] = mapped_column(ForeignKey("physio_slots.id", ondelete="CASCADE"))
    number: Mapped[int] = mapped_column(Integer)
    session_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(10), default="pending")
    report: Mapped[str | None] = mapped_column(String(5000))
    updated_by_name: Mapped[str | None] = mapped_column(String(200))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    slot: Mapped[PhysioSlot] = relationship(back_populates="sessions")


class Bill(Base):
    __tablename__ = "bills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Empty on bills without a phone number. The patient details below stay as billed.
    patient_id: Mapped[int | None] = mapped_column(ForeignKey("patients.id"), index=True)
    customer_name: Mapped[str | None] = mapped_column(String(200))
    patient_age: Mapped[int | None] = mapped_column(Integer)
    patient_gender: Mapped[str | None] = mapped_column(String(10))
    doctor_name: Mapped[str | None] = mapped_column(String(200))
    patient_phone: Mapped[str | None] = mapped_column(String(20))
    patient_address: Mapped[str | None] = mapped_column(String(300))
    payment_mode: Mapped[str] = mapped_column(String(20), default="Cash")
    # Optional discount in rupees, already taken off `total`.
    discount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0, server_default="0")
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    # Times edited after it was created; the earlier versions are in bill_revisions.
    edit_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    items: Mapped[list["BillItem"]] = relationship(
        back_populates="bill", cascade="all, delete-orphan", lazy="selectin", order_by="BillItem.id"
    )
    charges: Mapped[list["BillCharge"]] = relationship(
        back_populates="bill", cascade="all, delete-orphan", lazy="selectin", order_by="BillCharge.id"
    )


class BillItem(Base):
    __tablename__ = "bill_items"
    __table_args__ = (CheckConstraint("quantity > 0", name="ck_bill_item_quantity_positive"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    bill_id: Mapped[int] = mapped_column(ForeignKey("bills.id", ondelete="CASCADE"), index=True)
    # Nullable so a bill survives the medicine being deleted later; name/batch/price are
    # snapshotted at sale time for the same reason.
    medicine_id: Mapped[int | None] = mapped_column(ForeignKey("medicines.id", ondelete="SET NULL"))
    name: Mapped[str] = mapped_column(String(200))
    batch_no: Mapped[str] = mapped_column(String(50))
    expiry_date: Mapped[date | None] = mapped_column(Date)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    quantity: Mapped[int] = mapped_column(Integer)

    bill: Mapped[Bill] = relationship(back_populates="items")


class BillCharge(Base):
    """A non-medicine line on a bill: consultation, lab tests, nursing/bed or room charges."""

    __tablename__ = "bill_charges"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_bill_charge_quantity_positive"),
        CheckConstraint("price >= 0", name="ck_bill_charge_price_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    bill_id: Mapped[int] = mapped_column(ForeignKey("bills.id", ondelete="CASCADE"), index=True)
    category: Mapped[str] = mapped_column(String(20))
    description: Mapped[str] = mapped_column(String(200))
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    quantity: Mapped[int] = mapped_column(Integer, default=1)

    bill: Mapped[Bill] = relationship(back_populates="charges")


class StockHistory(Base):
    """One row per change to a medicine batch: who did it, when, and the old and new values.
    Medicine and user details are copied in (no foreign keys) so the record outlives both."""

    __tablename__ = "stock_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    medicine_id: Mapped[int] = mapped_column(Integer, index=True)
    medicine_name: Mapped[str] = mapped_column(String(200))
    batch_no: Mapped[str] = mapped_column(String(50))
    # added, edited, deleted, sold or bill_deleted
    action: Mapped[str] = mapped_column(String(20), index=True)
    # [{"field": "quantity", "old": 40, "new": 50}, ...]; old/new is null when added/deleted.
    changes: Mapped[list] = mapped_column(JSON, default=list)
    bill_id: Mapped[int | None] = mapped_column(Integer)
    user_id: Mapped[int] = mapped_column(Integer)
    user_name: Mapped[str] = mapped_column(String(200))
    user_login: Mapped[str] = mapped_column(String(254))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class BillEditRequest(Base):
    """A staff member's request to edit a bill. An admin or developer approves or rejects it;
    an approval allows one edit by the requester within 24 hours.
    Status: pending, approved, rejected, used, expired or cancelled (bill deleted).
    Names and bill details are copied in so the record outlives the bill and the accounts."""

    __tablename__ = "bill_edit_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    bill_id: Mapped[int] = mapped_column(Integer, index=True)
    bill_customer: Mapped[str | None] = mapped_column(String(200))
    bill_total: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    reason: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(20), index=True)
    requested_by_id: Mapped[int] = mapped_column(Integer, index=True)
    requested_by_name: Mapped[str] = mapped_column(String(200))
    requested_by_login: Mapped[str] = mapped_column(String(254))
    decided_by_name: Mapped[str | None] = mapped_column(String(200))
    decision_note: Mapped[str | None] = mapped_column(String(500))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BillRevision(Base):
    """The bill as it was before an edit, so the original is never lost."""

    __tablename__ = "bill_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    bill_id: Mapped[int] = mapped_column(Integer, index=True)
    revision: Mapped[int] = mapped_column(Integer)
    snapshot: Mapped[dict] = mapped_column(JSON)
    total_before: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    total_after: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    edited_by_id: Mapped[int] = mapped_column(Integer)
    edited_by_name: Mapped[str] = mapped_column(String(200))
    edited_by_login: Mapped[str] = mapped_column(String(254))
    request_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class Notification(Base):
    """One message for one person, e.g. a new edit request or a decision on one."""

    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(200))
    message: Mapped[str] = mapped_column(String(1000))
    request_id: Mapped[int | None] = mapped_column(Integer)
    bill_id: Mapped[int | None] = mapped_column(Integer)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class LabReport(Base):
    """A lab report. Tests, readings and charges are stored as a JSON snapshot so later changes
    to the test catalogue (names, prices, reference ranges) never alter a saved report."""

    __tablename__ = "lab_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    patient_name: Mapped[str] = mapped_column(String(200), index=True)
    patient_age: Mapped[int | None] = mapped_column(Integer)
    patient_gender: Mapped[str | None] = mapped_column(String(10))
    patient_phone: Mapped[str | None] = mapped_column(String(20))
    doctor_name: Mapped[str | None] = mapped_column(String(200))
    collected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    charges: Mapped[list] = mapped_column(JSON, default=list)
    tests: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class User(Base):
    """App account. Roles: developer > admin > staff_nurse / physiotherapist. `created_by_id`
    forms the hierarchy that decides which accounts an admin can see (everything created below
    them). Staff nurses and physiotherapists only reach the pages their can_* switches allow;
    developers and admins reach everything."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "role IN ('developer', 'admin', 'staff_nurse', 'physiotherapist')", name="ck_user_role"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Login identifier: mobile number for developers, email for admins and users.
    username: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(200))
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(20))
    # Granted by a developer; lets an admin create other admins.
    can_create_admins: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Page access switches for staff nurses and physiotherapists (ignored for admins/developers).
    can_stock: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    can_billing: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    can_lab: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # Off unless given: physiotherapy notes are medical records.
    can_physio: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    created_by: Mapped["User | None"] = relationship(remote_side=[id], lazy="joined")
