from sqlalchemy import Select, func, select
from sqlalchemy.orm import InstrumentedAttribute, Session


def paginate(
    db: Session, query: Select, id_column: InstrumentedAttribute, page: int, page_size: int
) -> dict:
    """One page of `query`, newest first. A page past the end returns the last page, e.g. after
    the only row on the last page was deleted."""
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = min(page, max(1, -(-total // page_size)))
    items = db.scalars(
        query.order_by(id_column.desc()).offset((page - 1) * page_size).limit(page_size)
    ).all()
    return {"items": items, "total": total, "page": page, "page_size": page_size}
