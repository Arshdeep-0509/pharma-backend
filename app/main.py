import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.config import settings
from app.database import Base, SessionLocal, engine
from app.notifications import expire_due
from app.patients import link_existing_bills
from app.realtime import hub
from app.routers import (
    auth,
    bills,
    edit_requests,
    lab_reports,
    medicines,
    notifications,
    patients,
    physio,
    reports,
    stock_history,
    users,
)
from app.security import get_current_user, require_permission


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Creates missing tables on startup. Swap for Alembic migrations once the schema evolves.
    prepare_database()
    hub.bind(asyncio.get_running_loop())
    expiry = asyncio.create_task(_expire_approvals())
    yield
    expiry.cancel()
    with suppress(asyncio.CancelledError):
        await expiry


def prepare_database() -> None:
    """Safe to run on every start: it only adds what is missing."""
    with engine.begin() as conn:
        Base.metadata.create_all(bind=conn)
        _lock_down_patient_tables(conn)  # same transaction, so they are never briefly open
    _add_missing_columns()
    with SessionLocal() as db:
        link_existing_bills(db)
        db.commit()


def _lock_down_patient_tables(conn) -> None:
    """Supabase gives its public API roles access to every new table. Medical records must only
    be reachable through this API, so shut those roles out. This app connects as the owner."""
    if engine.dialect.name != "postgresql":
        return
    for table in ("patients", "physio_slots", "physio_sessions"):
        if conn.scalar(text("SELECT relrowsecurity FROM pg_class WHERE oid = to_regclass(:t)"), {"t": table}):
            continue
        conn.execute(text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
        for role in conn.scalars(
            text("SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated')")
        ).all():
            conn.execute(text(f"REVOKE ALL ON {table}, {table}_id_seq FROM {role}"))


def _expire_once() -> None:
    with SessionLocal() as db:
        messages = expire_due(db)
        db.commit()
    hub.publish(messages)


async def _expire_approvals() -> None:
    """Every minute, expire bill edit approvals older than 24 hours and tell the requesters."""
    while True:
        await asyncio.sleep(60)
        try:
            await asyncio.to_thread(_expire_once)
        except Exception:
            logging.getLogger(__name__).exception("Expiring bill edit approvals failed")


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
            " ADD COLUMN IF NOT EXISTS patient_address VARCHAR(300),"
            " ADD COLUMN IF NOT EXISTS discount NUMERIC(12, 2) NOT NULL DEFAULT 0,"
            " ADD COLUMN IF NOT EXISTS edit_count INTEGER NOT NULL DEFAULT 0,"
            " ADD COLUMN IF NOT EXISTS edited_at TIMESTAMP WITH TIME ZONE"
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
        conn.execute(text(
            "ALTER TABLE bills ADD COLUMN IF NOT EXISTS patient_id INTEGER REFERENCES patients(id)"
        ))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_bills_patient_id ON bills (patient_id)"))
        # The physiotherapy switch: on for existing physiotherapists, off for everyone else.
        # Only when the column is new, so later choices made on the Users page are kept.
        if not conn.scalar(text(
            "SELECT 1 FROM pg_attribute WHERE attrelid = 'users'::regclass"
            " AND attname = 'can_physio' AND NOT attisdropped"
        )):
            conn.execute(text("ALTER TABLE users ADD COLUMN can_physio BOOLEAN NOT NULL DEFAULT FALSE"))
            conn.execute(text("UPDATE users SET can_physio = TRUE WHERE role = 'physiotherapist'"))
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
app.include_router(patients.router, dependencies=[Depends(require_permission("billing", "physio"))])
app.include_router(physio.router, dependencies=[Depends(require_permission("physio"))])
app.include_router(stock_history.router)  # admins and developers only, see the router
app.include_router(reports.router)  # admins and developers only, see the router
# Each route checks its own access; the WebSocket can't use request dependencies.
app.include_router(edit_requests.router)
app.include_router(notifications.router)


@app.get("/api/health", tags=["health"])
def health():
    return {"status": "ok"}
