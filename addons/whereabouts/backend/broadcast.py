"""WebSocket fan-out: every connect gets a full snapshot, then snapshots on change."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.websockets import WebSocket

log = logging.getLogger("whereabouts.broadcast")


class Broadcaster:
    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    @property
    def clients(self) -> set[WebSocket]:
        return self._clients

    async def connect(self, websocket: WebSocket, snapshot: dict[str, Any]) -> None:
        await websocket.accept()
        async with self._lock:
            self._clients.add(websocket)
        try:
            await websocket.send_json(snapshot)
        except Exception:
            await self.disconnect(websocket)

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._clients.discard(websocket)

    async def broadcast_snapshot(self, snapshot: dict[str, Any]) -> None:
        async with self._lock:
            clients = list(self._clients)
        if not clients:
            return
        dead: list[WebSocket] = []
        for ws in clients:
            try:
                await ws.send_json(snapshot)
            except Exception:
                dead.append(ws)
        for ws in dead:
            await self.disconnect(ws)
