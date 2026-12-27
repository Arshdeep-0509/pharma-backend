from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User
from app.realtime import hub
from app.schemas import UserCreate, UserOut, UserUpdate
from app.security import hash_password, require_roles

router = APIRouter(prefix="/api/users", tags=["users"])

manager = require_roles("developer", "admin")

STAFF_ROLES = ("staff_nurse", "physiotherapist")
SWITCHES = ("can_stock", "can_billing", "can_lab", "can_physio")
# Page access a staff role starts with; admins can change it per person afterwards.
ROLE_DEFAULTS = {
    "staff_nurse": {"can_stock": True, "can_billing": True, "can_lab": True, "can_physio": False},
    "physiotherapist": {"can_stock": False, "can_billing": False, "can_lab": False, "can_physio": True},
}


def _set_access(user: User, data) -> None:
    """Apply the switches given in `data`; the others keep their current value."""
    for field in SWITCHES:
        value = getattr(data, field)
        if value is not None:
            setattr(user, field, value)


def can_create(actor: User, role: str) -> bool:
    """Developer: admins and staff. Admin: staff, plus admins if a developer allowed it."""
    if role in STAFF_ROLES:
        return actor.role in ("developer", "admin")
    if role == "admin":
        return actor.role == "developer" or (actor.role == "admin" and actor.can_create_admins)
    return False


def visible_users(db: Session, actor: User) -> list[User]:
    """Developers see everyone else. Admins see every account created below them in the
    hierarchy: the accounts they made, the accounts those admins made, and so on."""
    users = db.scalars(select(User).order_by(User.created_at, User.id)).all()
    if actor.role == "developer":
        return [u for u in users if u.id != actor.id]

    children: dict[int, list[User]] = defaultdict(list)
    for u in users:
        if u.created_by_id is not None:
            children[u.created_by_id].append(u)
    result, stack = [], [actor.id]
    while stack:
        for child in children[stack.pop()]:
            result.append(child)
            stack.append(child.id)
    return sorted(result, key=lambda u: (u.created_at, u.id))


@router.get("", response_model=list[UserOut])
def list_users(actor: User = Depends(manager), db: Session = Depends(get_db)):
    return [UserOut.of(u) for u in visible_users(db, actor)]


@router.post("", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def create_user(data: UserCreate, actor: User = Depends(manager), db: Session = Depends(get_db)):
    if not can_create(actor, data.role):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"You aren't allowed to create {data.role} accounts")
    if data.can_create_admins and not (actor.role == "developer" and data.role == "admin"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a developer can let an admin create admins")

    user = User(
        username=data.email,
        full_name=data.full_name,
        password_hash=hash_password(data.password),
        role=data.role,
        can_create_admins=data.can_create_admins,
        created_by_id=actor.id,
        **ROLE_DEFAULTS.get(data.role, dict.fromkeys(SWITCHES, True)),
    )
    if data.role in STAFF_ROLES:
        _set_access(user, data)
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"An account with {data.email} already exists")
    db.refresh(user)
    return UserOut.of(user)


@router.patch("/{user_id}", response_model=UserOut)
def update_user(
    user_id: int, data: UserUpdate, actor: User = Depends(manager), db: Session = Depends(get_db)
):
    # Only accounts the actor can see can be changed, which also rules out changing yourself.
    target = next((u for u in visible_users(db, actor) if u.id == user_id), None)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    if data.can_create_admins is not None:
        if actor.role != "developer" or target.role != "admin":
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Only a developer can change an admin's permission to create admins",
            )
        target.can_create_admins = data.can_create_admins
    if data.is_active is not None:
        target.is_active = data.is_active

    changes_access = data.role is not None or any(getattr(data, f) is not None for f in SWITCHES)
    if changes_access and target.role not in STAFF_ROLES:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Role and page access can only be changed for staff nurses and physiotherapists",
        )
    if data.role is not None and data.role != target.role:
        target.role = data.role
        for field, value in ROLE_DEFAULTS[data.role].items():
            setattr(target, field, value)
    _set_access(target, data)

    db.commit()
    db.refresh(target)
    if not target.is_active:
        hub.close_user(target.id)  # end their live notification connection too
    return UserOut.of(target)
