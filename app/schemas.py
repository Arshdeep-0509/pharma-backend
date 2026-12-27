from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
    model_validator,
)
from pydantic.alias_generators import to_camel

from app.identity import normalize_email, normalize_phone

# JSON uses camelCase (batchNo, expiryDate) to match the frontend; Python uses snake_case.
_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, from_attributes=True)

Price = Annotated[
    Decimal,
    Field(ge=0, max_digits=10, decimal_places=2),
    PlainSerializer(float, return_type=float, when_used="json"),
]


class MedicineIn(BaseModel):
    model_config = _config

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    batch_no: Annotated[
        str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=1, max_length=50)
    ]
    expiry_date: date
    price: Price
    quantity: Annotated[int, Field(ge=0)]


class MedicineOut(MedicineIn):
    id: int


Amount = Annotated[Decimal, PlainSerializer(float, return_type=float, when_used="json")]


class BillItemIn(BaseModel):
    model_config = _config

    medicine_id: int
    quantity: Annotated[int, Field(ge=1)]


ChargeCategory = Literal["Consultation", "Lab", "Nursing", "Room", "Other"]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]


class BillChargeIn(BaseModel):
    """Consultation, lab, nursing/bed, room or other charge. The amount is whatever the
    counter entered — catalogue prices are only defaults."""

    model_config = _config

    category: ChargeCategory
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    price: Price
    quantity: Annotated[int, Field(ge=1, le=1000)] = 1


class BillChargeOut(BillChargeIn):
    price: Amount


class BillIn(BaseModel):
    model_config = _config

    customer_name: ShortText | None = None
    patient_age: Annotated[int, Field(ge=0, le=150)] | None = None
    patient_gender: Literal["M", "F", "O"] | None = None
    doctor_name: ShortText | None = None
    patient_phone: Annotated[str, StringConstraints(strip_whitespace=True, max_length=20)] | None = None
    patient_address: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None = None
    payment_mode: Literal["Cash", "UPI", "Card"] = "Cash"
    # Optional, in rupees; can't be more than the bill (checked when the bill is created).
    discount: Price = Decimal(0)
    items: list[BillItemIn] = []
    charges: Annotated[list[BillChargeIn], Field(max_length=100)] = []

    @model_validator(mode="after")
    def _not_empty(self):
        if not self.items and not self.charges:
            raise ValueError("Add at least one medicine or charge to the bill")
        return self


class BillItemOut(BaseModel):
    model_config = _config

    medicine_id: int | None
    name: str
    batch_no: str
    expiry_date: date | None
    price: Amount
    quantity: int


class BillOut(BaseModel):
    model_config = _config

    id: int
    patient_id: int | None = None
    customer_name: str | None
    patient_age: int | None
    patient_gender: str | None
    doctor_name: str | None
    patient_phone: str | None = None
    patient_address: str | None = None
    payment_mode: str
    discount: Amount = Decimal(0)
    total: Amount
    created_at: datetime
    edit_count: int = 0
    edited_at: datetime | None = None
    items: list[BillItemOut]
    charges: list[BillChargeOut] = []


class BillRevisionOut(BaseModel):
    """The bill before one edit. `snapshot` is the full bill as it was (BillOut's JSON)."""

    model_config = _config

    id: int
    bill_id: int
    revision: int
    total_before: Amount
    total_after: Amount
    edited_by_name: str
    edited_by_login: str
    request_id: int | None
    created_at: datetime
    snapshot: dict


# --- Bill edit requests and notifications ------------------------------------------------

EditRequestStatus = Literal["pending", "approved", "rejected", "used", "expired", "cancelled"]


class EditRequestIn(BaseModel):
    model_config = _config

    bill_id: int
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class DecisionIn(BaseModel):
    model_config = _config

    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


class EditRequestOut(BaseModel):
    model_config = _config

    id: int
    bill_id: int
    bill_customer: str | None
    bill_total: Amount
    reason: str
    status: EditRequestStatus
    requested_by_id: int
    requested_by_name: str
    requested_by_login: str
    decided_by_name: str | None
    decision_note: str | None
    decided_at: datetime | None
    expires_at: datetime | None
    used_at: datetime | None
    created_at: datetime


class NotificationOut(BaseModel):
    model_config = _config

    id: int
    kind: str
    title: str
    message: str
    request_id: int | None
    bill_id: int | None
    read_at: datetime | None
    created_at: datetime


class NotificationList(BaseModel):
    model_config = _config

    items: list[NotificationOut]
    unread: int


class BillPage(BaseModel):
    model_config = _config

    items: list[BillOut]
    total: int
    page: int
    page_size: int


# --- Stock history -----------------------------------------------------------------------

StockAction = Literal["added", "edited", "deleted", "sold", "bill_deleted", "bill_edited"]


class StockChange(BaseModel):
    model_config = _config

    field: str
    old: str | int | float | None
    new: str | int | float | None


class StockHistoryOut(BaseModel):
    model_config = _config

    id: int
    medicine_id: int
    medicine_name: str
    batch_no: str
    action: StockAction
    changes: list[StockChange]
    bill_id: int | None
    user_name: str
    user_login: str
    created_at: datetime


class PaymentModeTotal(BaseModel):
    model_config = _config

    mode: str
    count: int
    total: Amount


class MedicineSold(BaseModel):
    model_config = _config

    name: str
    batch_no: str
    units: int
    amount: Amount


class ChargeTotal(BaseModel):
    model_config = _config

    category: str
    total: Amount


class PersonActivity(BaseModel):
    """What one person did that day. `bills` counts only bills with medicines, since only
    medicine sales are recorded against a person."""

    model_config = _config

    user_name: str
    user_login: str
    added: int
    restocked: int
    edited: int
    deleted: int
    bills: int
    units_sold: int


class DailyReport(BaseModel):
    model_config = _config

    date: date
    bill_count: int
    bill_total: Amount
    units_sold: int
    payment_modes: list[PaymentModeTotal]
    medicines_sold: list[MedicineSold]
    charges: list[ChargeTotal]
    # New batches entered, and existing batches whose quantity went up (stock arriving).
    new_batches: list[StockHistoryOut]
    restocked: list[StockHistoryOut]
    # Other edits to existing batches (quantity down, price, expiry, name or batch no.).
    edited: list[StockHistoryOut]
    deleted: list[StockHistoryOut]
    people: list[PersonActivity]
    # Bills edited on this day (whenever they were created), with who edited them.
    bill_edits: list[BillRevisionOut] = []


class StockHistoryPage(BaseModel):
    model_config = _config

    items: list[StockHistoryOut]
    total: int
    page: int
    page_size: int


# --- Lab reports -------------------------------------------------------------------------

def Text(max_length: int):  # noqa: N802 - used like a type
    return Annotated[str, StringConstraints(strip_whitespace=True, max_length=max_length)]


class LabResult(BaseModel):
    """One reading row, e.g. Haemoglobin 13.2 g/dL (13-17). Unit, reference and method are
    copied from the catalogue when the report is created so the report is self-contained."""

    model_config = _config

    section: Text(100) | None = None
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
    value: Text(100) = ""
    unit: Text(50) | None = None
    reference: Text(300) | None = None
    method: Text(150) | None = None
    flag: Literal["H", "L"] | None = None


class LabTest(BaseModel):
    model_config = _config

    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)]
    short_name: Text(100)
    full_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    department: Text(100) | None = None
    sample_type: Text(60) | None = None
    results: Annotated[list[LabResult], Field(max_length=80)]
    comments: Annotated[list[Text(1000)], Field(max_length=20)] = []


class LabCharge(BaseModel):
    """A priced line: a package (e.g. Complete Health Checkup) or a single test."""

    model_config = _config

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    amount: Price


class LabReportIn(BaseModel):
    model_config = _config

    patient_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    patient_age: Annotated[int, Field(ge=0, le=150)] | None = None
    patient_gender: Literal["M", "F", "O"] | None = None
    patient_phone: Text(20) | None = None
    doctor_name: ShortText | None = None
    collected_at: datetime | None = None
    tests: Annotated[list[LabTest], Field(min_length=1, max_length=40)]
    charges: Annotated[list[LabCharge], Field(max_length=40)] = []


class LabReportOut(LabReportIn):
    id: int
    total: Amount
    created_at: datetime
    updated_at: datetime


class LabReportPage(BaseModel):
    model_config = _config

    items: list[LabReportOut]
    total: int
    page: int
    page_size: int


# --- Patients and physiotherapy ----------------------------------------------------------

PatientName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
VisitDate = Annotated[date, Field(ge=date(2000, 1, 1), le=date(2100, 1, 1))]
Notes = Annotated[str, StringConstraints(strip_whitespace=True, max_length=5000)]


class PatientMatch(BaseModel):
    """What billing sees about a registered patient: never any physiotherapy details."""

    model_config = _config

    id: int
    name: str
    phone: str
    age: int | None
    gender: str | None


class PatientIn(BaseModel):
    model_config = _config

    name: PatientName
    phone: Annotated[str, AfterValidator(normalize_phone)]
    age: Annotated[int, Field(ge=0, le=150)]
    gender: Literal["M", "F", "O"]


class PhysioSlotIn(BaseModel):
    model_config = _config

    start_date: VisitDate
    chief_complaint: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    diagnosis: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None
    examination: Notes | None = None
    treatment: Notes | None = None
    # For the whole course, not per session.
    charges: Price
    session_count: Annotated[int, Field(ge=1, le=100)]


class PhysioPatientCreate(PatientIn):
    slot: PhysioSlotIn


class PhysioSessionIn(BaseModel):
    model_config = _config

    session_date: VisitDate
    status: Literal["pending", "done", "missed"]
    report: Notes | None = None


class PhysioSessionOut(PhysioSessionIn):
    id: int
    number: int
    updated_by_name: str | None
    updated_at: datetime | None


class PhysioSlotOut(BaseModel):
    model_config = _config

    id: int
    start_date: date
    chief_complaint: str
    diagnosis: str | None
    examination: str | None
    treatment: str | None
    charges: Amount
    created_by_name: str
    created_at: datetime
    sessions: list[PhysioSessionOut]


class PhysioPatientOut(PatientMatch):
    created_at: datetime
    slots: list[PhysioSlotOut]


class PatientRow(PatientMatch):
    """A line in the hospital-wide patient list."""

    source: str
    created_at: datetime
    bill_count: int
    slot_count: int


class PatientPage(BaseModel):
    model_config = _config

    items: list[PatientRow]
    total: int
    page: int
    page_size: int


class PatientBill(BaseModel):
    model_config = _config

    id: int
    created_at: datetime
    doctor_name: str | None
    payment_mode: str
    total: Amount


class PatientDetails(PatientMatch):
    source: str
    created_at: datetime
    bills: list[PatientBill]
    slots: list[PhysioSlotOut]


class PhysioPatientRow(PatientMatch):
    """A line in the patient list, with progress on the latest slot."""

    created_at: datetime
    slot_count: int
    sessions_done: int
    sessions_pending: int
    sessions_total: int


class PhysioPatientPage(BaseModel):
    model_config = _config

    items: list[PhysioPatientRow]
    total: int
    page: int
    page_size: int


class BillDeleteOut(BaseModel):
    model_config = _config

    id: int
    restocked_units: int
    # Lines whose medicine batch no longer exists, so their units couldn't be returned.
    skipped_lines: int


Role = Literal["developer", "admin", "staff_nurse", "physiotherapist"]
# Roles whose page access is set by the switches below; developers and admins see everything.
StaffRole = Literal["staff_nurse", "physiotherapist"]
Phone = Annotated[str, AfterValidator(normalize_phone)]
Email = Annotated[str, StringConstraints(max_length=254), AfterValidator(normalize_email)]
Password = Annotated[str, StringConstraints(min_length=8, max_length=128)]
FullName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class LoginIn(BaseModel):
    model_config = _config

    # Developers: mobile number. Admins and users: email.
    identifier: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=254)]
    password: Annotated[str, StringConstraints(max_length=128)]


class RegisterIn(BaseModel):
    """One-time developer setup — developers sign in with their mobile number."""

    model_config = _config

    phone: Phone
    full_name: FullName
    password: Password


class UserCreate(BaseModel):
    """Admins and users sign in with their email."""

    model_config = _config

    email: Email
    full_name: FullName
    password: Password
    role: Literal["admin", "staff_nurse", "physiotherapist"]
    can_create_admins: bool = False
    # Page access for staff roles. Left out: the role's defaults.
    can_stock: bool | None = None
    can_billing: bool | None = None
    can_lab: bool | None = None
    can_physio: bool | None = None


class UserUpdate(BaseModel):
    model_config = _config

    is_active: bool | None = None
    can_create_admins: bool | None = None
    # Staff accounts only. A new role resets the switches to that role's defaults, unless the
    # same request also sets them.
    role: StaffRole | None = None
    can_stock: bool | None = None
    can_billing: bool | None = None
    can_lab: bool | None = None
    can_physio: bool | None = None


class UserOut(BaseModel):
    model_config = _config

    id: int
    full_name: str
    role: Role
    email: str | None = None
    phone: str | None = None
    can_create_admins: bool
    is_active: bool
    can_stock: bool
    can_billing: bool
    can_lab: bool
    can_physio: bool
    created_by_id: int | None
    created_by_name: str | None = None
    created_at: datetime

    @classmethod
    def of(cls, user) -> "UserOut":
        out = cls.model_validate(user)
        # One stored identifier, exposed under the name that matches the role.
        if user.role == "developer":
            out.phone = user.username
        else:
            out.email = user.username
        out.created_by_name = user.created_by.full_name if user.created_by else None
        return out


class SetupStatus(BaseModel):
    model_config = _config

    needs_setup: bool
