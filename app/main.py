from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.config import settings
from app.database import Base, engine
from app.routers import auth, bills, lab_reports, medicines, stock_history, users
from app.security import get_current_user, require_permission


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Creates missing tables on startup. Swap for Alembic migrations once the schema evolves.
    Base.metadata.create_all(bind=engine)
    _add_missing_columns()
    yield


def _add_missing_columns() -> None:
    """create_all() never alters existing tables, so add columns introduced after first deploy."""
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE bills"
            " ADD COLUMN IF NOT EXISTS patient_age INTEGER,"
            " ADD COLUMN IF NOT EXISTS patient_gender VARCHAR(10),"
            " ADD COLUMN IF NOT EXISTS doctor_name VARCHAR(200),"
            " ADD COLUMN IF NOT EXISTS payment_mode VARCHAR(20) NOT NULL DEFAULT 'Cash',"
            " ADD COLUMN IF NOT EXISTS patient_phone VARCHAR(20),"
            " ADD COLUMN IF NOT EXISTS patient_address VARCHAR(300)"
        ))
        conn.execute(text("ALTER TABLE bill_items ADD COLUMN IF NOT EXISTS expiry_date DATE"))
        # Login identifiers became emails (up to 254 chars) after the table was first created.
        conn.execute(text("ALTER TABLE users ALTER COLUMN username TYPE VARCHAR(254)"))
        # Page access switches. Existing accounts keep full access (all on).
        conn.execute(text(
            "ALTER TABLE users"
            " ADD COLUMN IF NOT EXISTS can_stock BOOLEAN NOT NULL DEFAULT TRUE,"
            " ADD COLUMN IF NOT EXISTS can_billing BOOLEAN NOT NULL DEFAULT TRUE,"
            " ADD COLUMN IF NOT EXISTS can_lab BOOLEAN NOT NULL DEFAULT TRUE"
        ))
        # The "user" role became "staff_nurse" when physiotherapists were added. Done once:
        # skipped when the constraint already allows the new roles.
        rule = conn.scalar(text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
            " WHERE conrelid = 'users'::regclass AND conname = 'ck_user_role'"
        ))
        if rule is None or "physiotherapist" not in rule:
            conn.execute(text("ALTER TABLE users DROP CONSTRAINT IF EXISTS ck_user_role"))
            conn.execute(text("UPDATE users SET role = 'staff_nurse' WHERE role = 'user'"))
            conn.execute(text(
                "ALTER TABLE users ADD CONSTRAINT ck_user_role CHECK"
                " (role IN ('developer', 'admin', 'staff_nurse', 'physiotherapist'))"
            ))


app = FastAPI(title="PharmaStock API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,  # the session cookie travels with API calls
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(users.router)
# Each area needs a logged-in account with that page's switch on (admins and developers always
# pass). Medicines check per route: billing also reads the medicine list.
app.include_router(medicines.router, dependencies=[Depends(get_current_user)])
app.include_router(bills.router, dependencies=[Depends(require_permission("billing"))])
app.include_router(lab_reports.router, dependencies=[Depends(require_permission("lab"))])
app.include_router(stock_history.router)  # admins and developers only, see the router


@app.get("/api/health", tags=["health"])
def health():
    return {"status": "ok"}
