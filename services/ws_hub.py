import asyncio
import json
from typing import Any, Optional, Set

from fastapi import WebSocket


class WebSocketHub:
    """Single-event-loop WebSocket broadcaster with thread-safe bridge."""

    def __init__(self) -> None:
        self._connections: Set[WebSocket] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self._connections.add(websocket)

    def disconnect(self, websocket: WebSocket) -> None:
        self._connections.discard(websocket)

    @property
    def connection_count(self) -> int:
        return len(self._connections)

    async def broadcast(self, event_type: str, data: Any) -> None:
        if not self._connections:
            return
        payload = json.dumps({"type": event_type, "data": data}, ensure_ascii=False)
        dead = []
        for ws in list(self._connections):
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._connections.discard(ws)

    def broadcast_threadsafe(self, event_type: str, data: Any) -> None:
        """Schedule a broadcast safely from a background worker thread."""
        loop = self._loop
        if loop is None or loop.is_closed() or not self._connections:
            return
        try:
            asyncio.run_coroutine_threadsafe(self.broadcast(event_type, data), loop)
        except Exception:
            pass


ws_hub = WebSocketHub()
