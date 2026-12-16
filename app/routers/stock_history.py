from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import StockHistory
from app.pagination import paginate
from app.schemas import StockAction, StockHistoryPage
from app.security import require_roles

# Read-only: entries are written by app/history.py and can't be changed through the API.
router = APIRouter(
    prefix="/api/stock-history",
    tags=["stock history"],
    dependencies=[Depends(require_roles("developer", "admin"))],
)


@router.get("", response_model=StockHistoryPage)
def list_history(
    q: str = Query("", max_length=200),
    action: StockAction | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100, alias="pageSize"),
    db: Session = Depends(get_db),
):
    """Stock changes, newest first. `q` matches medicine, batch number or the person."""
    query = select(StockHistory)
    if action:
        query = query.where(StockHistory.action == action)
    if q := q.strip():
        query = query.where(
            or_(
                *(
                    column.icontains(q, autoescape=True)
                    for column in (
                        StockHistory.medicine_name,
                        StockHistory.batch_no,
                        StockHistory.user_name,
                        StockHistory.user_login,
                    )
                )
            )
        )
    return paginate(db, query, StockHistory.id, page, page_size)
