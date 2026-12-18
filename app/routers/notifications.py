from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal, get_db
from app.models import Notification, User
from app.notifications import utcnow
from app.realtime import hub
from app.schemas import NotificationList, NotificationOut
from app.security import COOKIE_NAME, get_current_user, user_from_token

router = APIRouter(prefix="/api/notifications", tags=["notifications"])


@router.get("", response_model=NotificationList)
def list_notifications(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The latest 50 notifications and how many are unread."""
    mine = Notification.user_id == user.id
    items = db.scalars(select(Notification).where(mine).order_by(Notification.id.desc()).limit(50)).all()
    unread = db.scalar(select(func.count()).where(mine, Notification.read_at.is_(None))) or 0
    return {"items": items, "unread": unread}


@router.post("/{notification_id}/read", response_model=NotificationOut)
def mark_read(notification_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    note = db.get(Notification, notification_id)
    if note is None or note.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Notification not found")
    if note.read_at is None:
        note.read_at = utcnow()
        db.commit()
    return note


@router.post("/read-all", status_code=status.HTTP_204_NO_CONTENT)
def mark_all_read(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    db.execute(
        update(Notification)
        .where(Notification.user_id == user.id, Notification.read_at.is_(None))
        .values(read_at=utcnow())
    )
    db.commit()


def _user_id(token: str | None) -> int | None:
    with SessionLocal() as db:
        user = user_from_token(token, db)
        return user.id if user else None


@router.websocket("/ws")
async def notifications_socket(ws: WebSocket):
    """Live notifications. Signed in with the same session cookie as the rest of the API; only
    the app's own origins may connect (browsers always send Origin, so other sites can't use a
    visitor's cookie here). The client sends "ping" about every 25 s and gets "pong" back."""
    if ws.headers.get("origin") not in settings.cors_origin_list:
        await ws.close(code=1008)
        return
    user_id = await run_in_threadpool(_user_id, ws.cookies.get(COOKIE_NAME))
    if user_id is None:
        await ws.close(code=1008)
        return
    await ws.accept()
    hub.connect(user_id, ws)
    try:
        while True:
            if await ws.receive_text() == "ping":
                await ws.send_text("pong")
    except WebSocketDisconnect:
        pass
    finally:
        hub.disconnect(user_id, ws)
