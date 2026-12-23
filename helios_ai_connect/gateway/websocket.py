from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket

from .models import DeviceRecord


@dataclass(slots=True)
class ConnectionState:
    websocket: WebSocket
    device_id: str = ""
    role: str = "agent"
    authenticated: bool = False
    pending: dict[str, asyncio.Future] = field(default_factory=dict)


class ConnectionHub:
    def __init__(self):
        self._connections: dict[str, ConnectionState] = {}
        self._socket_index: dict[int, str] = {}
        self._lock = asyncio.Lock()

    async def attach(self, websocket: WebSocket, *, role: str = "agent") -> ConnectionState:
        state = ConnectionState(websocket=websocket, role=role)
        async with self._lock:
            key = id(websocket)
            self._socket_index[key] = ""
        return state

    @staticmethod
    def _reject_all(state: ConnectionState, error: str) -> None:
        for future in state.pending.values():
            if not future.done():
                future.set_exception(RuntimeError(error))
        state.pending.clear()

    async def register(self, websocket: WebSocket, device_id: str, *, role: str = "agent") -> ConnectionState:
        state = ConnectionState(websocket=websocket, device_id=device_id, role=role, authenticated=True)
        async with self._lock:
            old = self._connections.get(device_id)
            self._connections[device_id] = state
            self._socket_index[id(websocket)] = device_id
            if old is not None and old.websocket is not websocket:
                self._socket_index.pop(id(old.websocket), None)
                self._reject_all(old, "Device reconnected on a new connection.")
            else:
                old = None
        if old is not None:
            try:
                await old.websocket.close(code=1000, reason="Replaced by a new connection.")
            except Exception:
                pass
        return state

    async def unregister(self, websocket: WebSocket) -> str:
        async with self._lock:
            device_id = self._socket_index.pop(id(websocket), "")
            if not device_id:
                return ""
            state = self._connections.get(device_id)
            if state is None or state.websocket is not websocket:
                # A newer connection already replaced this socket; the
                # stale socket's disconnect must not evict it.
                return ""
            self._connections.pop(device_id, None)
            self._reject_all(state, "Device disconnected.")
            return device_id

    async def device_id_for(self, websocket: WebSocket) -> str:
        async with self._lock:
            device_id = self._socket_index.get(id(websocket), "")
            state = self._connections.get(device_id) if device_id else None
            if state is None or state.websocket is not websocket or not state.authenticated:
                return ""
            return device_id

    async def discard_pending(self, device_id: str, request_id: str) -> None:
        async with self._lock:
            state = self._connections.get(str(device_id))
            if state is not None:
                state.pending.pop(request_id, None)

    async def get(self, device_id: str) -> ConnectionState | None:
        async with self._lock:
            return self._connections.get(str(device_id))

    async def send_to_device(self, device_id: str, message: dict[str, Any]) -> bool:
        state = await self.get(device_id)
        if state is None:
            return False
        try:
            await state.websocket.send_json(message)
        except Exception:
            return False
        return True

    async def broadcast_chat_message(self, message: dict[str, Any]) -> None:
        async with self._lock:
            states = list(self._connections.values())
        for state in states:
            try:
                await state.websocket.send_json(message)
            except Exception:
                pass

    async def broadcast_notification(self, message: dict[str, Any]) -> None:
        async with self._lock:
            states = list(self._connections.values())
        for state in states:
            try:
                await state.websocket.send_json(message)
            except Exception:
                pass

    async def set_pending(self, device_id: str, request_id: str) -> asyncio.Future:
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        async with self._lock:
            state = self._connections.get(device_id)
            if state is None:
                future.set_exception(RuntimeError("Device connection is unavailable."))
                return future
            state.pending[request_id] = future
        return future

    async def resolve_pending(self, device_id: str, request_id: str, payload: dict[str, Any]) -> None:
        async with self._lock:
            state = self._connections.get(device_id)
            if state is None:
                return
            future = state.pending.pop(request_id, None)
        if future and not future.done():
            future.set_result(payload)

    async def reject_pending(self, device_id: str, request_id: str, error: str) -> None:
        async with self._lock:
            state = self._connections.get(device_id)
            if state is None:
                return
            future = state.pending.pop(request_id, None)
        if future and not future.done():
            future.set_exception(RuntimeError(error))

    async def close_device(self, device_id: str, code: int = 1000, reason: str = "") -> bool:
        async with self._lock:
            state = self._connections.pop(str(device_id), None)
            if state is not None:
                self._socket_index.pop(id(state.websocket), None)
                self._reject_all(state, "Device connection closed.")
        if state is None:
            return False
        try:
            await state.websocket.close(code=code, reason=reason)
        except Exception:
            return False
        return True
