import re

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import LabReport
from app.pagination import paginate
from app.schemas import LabReportIn, LabReportOut, LabReportPage
from app.security import require_roles

router = APIRouter(prefix="/api/lab-reports", tags=["lab reports"])


def _apply(report: LabReport, data: LabReportIn) -> None:
    report.patient_name = data.patient_name
    report.patient_age = data.patient_age
    report.patient_gender = data.patient_gender
    report.patient_phone = data.patient_phone or None
    report.doctor_name = data.doctor_name or None
    report.collected_at = data.collected_at
    # JSON columns hold plain dicts; mode="json" turns Decimal prices into numbers.
    report.tests = [t.model_dump(mode="json") for t in data.tests]
    report.charges = [c.model_dump(mode="json") for c in data.charges]
    report.total = sum(c.amount for c in data.charges)


def _get(db: Session, report_id: int) -> LabReport:
    report = db.get(LabReport, report_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Lab report not found")
    return report


@router.get("", response_model=LabReportPage)
def list_reports(
    q: str = Query("", max_length=200),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100, alias="pageSize"),
    db: Session = Depends(get_db),
):
    """All reports, newest first. `q` matches report number, patient name, phone or doctor."""
    query = select(LabReport)
    if q := q.strip():
        matches = [
            column.icontains(q, autoescape=True)
            for column in (LabReport.patient_name, LabReport.patient_phone, LabReport.doctor_name)
        ]
        # "LR-00042", "lr42" and "42" all find report 42.
        if number := re.fullmatch(r"(?:LR-?)?0*(\d{1,9})", q, re.IGNORECASE):
            matches.append(LabReport.id == int(number[1]))
        query = query.where(or_(*matches))
    return paginate(db, query, LabReport.id, page, page_size)


@router.get("/{report_id}", response_model=LabReportOut)
def get_report(report_id: int, db: Session = Depends(get_db)):
    return _get(db, report_id)


@router.post("", response_model=LabReportOut, status_code=status.HTTP_201_CREATED)
def create_report(data: LabReportIn, db: Session = Depends(get_db)):
    report = LabReport()
    _apply(report, data)
    db.add(report)
    db.commit()
    db.refresh(report)
    return report


@router.put("/{report_id}", response_model=LabReportOut)
def update_report(report_id: int, data: LabReportIn, db: Session = Depends(get_db)):
    """Readings often arrive after the sample is registered, so reports stay editable."""
    report = _get(db, report_id)
    _apply(report, data)
    db.commit()
    db.refresh(report)
    return report


@router.delete(
    "/{report_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_roles("developer", "admin"))],
)
def delete_report(report_id: int, db: Session = Depends(get_db)):
    db.delete(_get(db, report_id))
    db.commit()
