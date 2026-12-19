"""Live notifications over WebSockets.

Open connections are kept in this process's memory, which is right while the API runs as one
uvicorn process. Running several processes or servers would need a shared channel (e.g. Redis)
so a message published in one reaches sockets held by another.

Notifications are always saved in the database first and published only after the commit, so a
dropped or missing connection loses nothing: the app reloads unread notifications on connect.
"""

import asyncio
import logging
from collections import defaultdict

from fastapi import WebSocket

log = logging.getLogger(__name__)

Message = tuple[int, dict]  # (user id, JSON payload)


class Hub:
    def __init__(self) -> None:
        self._sockets: dict[int, set[WebSocket]] = defaultdict(set)
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        """Called at startup with the server's event loop."""
        self._loop = loop

    def connect(self, user_id: int, ws: WebSocket) -> None:
        self._sockets[user_id].add(ws)

    def disconnect(self, user_id: int, ws: WebSocket) -> None:
        sockets = self._sockets.get(user_id)
        if sockets is not None:
            sockets.discard(ws)
            if not sockets:
                del self._sockets[user_id]

    async def _send(self, user_id: int, payload: dict) -> None:
        for ws in list(self._sockets.get(user_id, ())):
            try:
                await ws.send_json(payload)
            except Exception:  # closed under us; its own handler will clean up too
                self.disconnect(user_id, ws)

    async def _close(self, user_id: int) -> None:
        for ws in list(self._sockets.get(user_id, ())):
            try:
                await ws.close(code=4401)
            except Exception:
                pass
            self.disconnect(user_id, ws)

    def _run(self, coro) -> None:
        if self._loop is None or self._loop.is_closed():
            coro.close()
            return
        asyncio.run_coroutine_threadsafe(coro, self._loop)

    def publish(self, messages: list[Message]) -> None:
        """Send after the database commit. Safe to call from the sync routes' worker threads."""
        for user_id, payload in messages:
            if user_id in self._sockets:
                self._run(self._send(user_id, payload))

    def close_user(self, user_id: int) -> None:
        """Drop a deactivated account's open connections."""
        if user_id in self._sockets:
            self._run(self._close(user_id))


hub = Hub()
