from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
import uvicorn

from .authentication import constant_time_equals
from .capability_manager import CapabilityManager
from .command_router import CommandRouter
from .device_manager import DEFAULT_DEVICE_TTL_SECONDS, DeviceManager
from .discovery import GatewayDiscovery, local_ip
from .models import PairingOffer
from .pairing import PairingManager
from .protocol import ProtocolTypes, build_message, validate_message, now_iso, new_request_id
from .websocket import ConnectionHub
from .mobile_portal import get_mobile_portal_html
from .sync_store import SyncStore, validate_sync_payload


def _default_config_path(base_dir: Path) -> Path:
    return Path(base_dir) / "config" / "helios-ai_connect.json"


def _default_registry_path(base_dir: Path) -> Path:
    return Path(base_dir) / "config" / "helios-ai_connect" / "devices.json"


@dataclass(slots=True)
class HeliosAiGatewayConfig:
    host: str = "0.0.0.0"
    port: int = 8765
    enabled: bool = True
    advertise: bool = True
    service_name: str = "_heliosai._tcp.local."
    pairing_ttl_seconds: int = 300
    request_timeout_seconds: int = 30
    # Absolute lifetime of a paired-device credential. After this the
    # device gets DEVICE_EXPIRED and must re-pair; there is no silent
    # renewal, so a stolen secret has a bounded useful life.
    device_ttl_seconds: int = DEFAULT_DEVICE_TTL_SECONDS
    admin_token: str = ""
    config_path: Path | None = None
    registry_path: Path | None = None

    @classmethod
    def load(cls, base_dir: Path, override: dict[str, Any] | None = None) -> "HeliosAiGatewayConfig":
        base_dir = Path(base_dir)
        data: dict[str, Any] = {
            "host": "0.0.0.0",
            "port": 8765,
            "enabled": True,
            "advertise": True,
            "service_name": "_heliosai._tcp.local.",
            "pairing_ttl_seconds": 300,
            "request_timeout_seconds": 30,
            "device_ttl_seconds": DEFAULT_DEVICE_TTL_SECONDS,
        }
        config_path = _default_config_path(base_dir)
        if config_path.exists():
            try:
                data.update(json.loads(config_path.read_text(encoding="utf-8")))
            except Exception:
                pass
        if override:
            data.update({k: v for k, v in override.items() if v is not None})
        # Migrate legacy hyphenated NSD service type saved by older installs.
        if str(data.get("service_name", "")).strip().lower() == "_helios-ai._tcp.local.":
            data["service_name"] = "_heliosai._tcp.local."
        return cls(
            host=str(data.get("host", "0.0.0.0")),
            port=int(data.get("port", 8765)),
            enabled=bool(data.get("enabled", True)),
            advertise=bool(data.get("advertise", True)),
            service_name=str(data.get("service_name", "_heliosai._tcp.local.")),
            pairing_ttl_seconds=int(data.get("pairing_ttl_seconds", 300)),
            request_timeout_seconds=int(data.get("request_timeout_seconds", 30)),
            device_ttl_seconds=int(data.get("device_ttl_seconds", DEFAULT_DEVICE_TTL_SECONDS)),
            admin_token=str(os.environ.get("HELIOS_GATEWAY_ADMIN_TOKEN") or ""),
            config_path=config_path,
            registry_path=_default_registry_path(base_dir),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "enabled": self.enabled,
            "advertise": self.advertise,
            "service_name": self.service_name,
            "pairing_ttl_seconds": self.pairing_ttl_seconds,
            "request_timeout_seconds": self.request_timeout_seconds,
            "device_ttl_seconds": self.device_ttl_seconds,
        }

    def save(self) -> None:
        if self.config_path is None:
            return
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")


class HeliosAiGateway:
    def __init__(self, base_dir: Path, config: HeliosAiGatewayConfig | None = None):
        self.base_dir = Path(base_dir)
        self.config = config or HeliosAiGatewayConfig.load(self.base_dir)
        self.device_manager = DeviceManager(
            self.config.registry_path or _default_registry_path(self.base_dir),
            device_ttl_seconds=self.config.device_ttl_seconds,
        )
        self.capability_manager = CapabilityManager()
        self.hub = ConnectionHub()
        self.command_router = CommandRouter(self.device_manager, self.hub, self.capability_manager)
        self.pairing_manager = PairingManager(self.config.service_name, self.config.pairing_ttl_seconds)
        self.discovery = GatewayDiscovery(self.config.service_name)
        self._running = False
        self._shutdown = threading.Event()
        self._server: uvicorn.Server | None = None
        self._log: list[dict[str, Any]] = []
        self._pending_requests: dict[str, dict[str, Any]] = {}
        self.on_chat_message = None
        # Phone sync (SMS / location / screened calls): in-memory only.
        # Optional desktop hooks, called with the stored record dict:
        # on_sms_received, on_location_update, on_call_screened.
        self.sync_store = SyncStore()
        self.on_sms_received = None
        self.on_location_update = None
        self.on_call_screened = None
        self.app = self._build_app()

    def is_running(self) -> bool:
        return self._running and not self._shutdown.is_set()

    def request_shutdown(self) -> None:
        self._shutdown.set()
        if self._server is not None:
            self._server.should_exit = True

    def _append_log(self, event_type: str, **payload: Any) -> None:
        entry = {"type": event_type, "timestamp": now_iso(), **payload}
        self._log.append(entry)
        self._log = self._log[-200:]

    def log(self) -> list[dict[str, Any]]:
        return list(self._log)

    def list_devices(self) -> list[dict[str, Any]]:
        return self.device_manager.list_devices()

    def get_device(self, device_or_target: str) -> dict[str, Any] | None:
        query = str(device_or_target or "").strip()
        if not query:
            return None
        record = self.device_manager.get(query)
        if record is None:
            matches = self.device_manager.resolve(query)
            record = matches[0] if len(matches) == 1 else None
        return record.to_dict() if record else None

    def resolve_devices(self, query: str) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self.device_manager.resolve(query)]

    def rename_device(self, device_or_target: str, new_name: str) -> dict[str, Any]:
        query = str(device_or_target or "").strip()
        record = self.device_manager.get(query)
        if record is None:
            matches = self.device_manager.resolve(query)
            if len(matches) == 1:
                record = matches[0]
            elif len(matches) > 1:
                return {
                    "success": False,
                    "error": "Multiple devices matched the request.",
                    "error_code": "MULTIPLE_DEVICES",
                    "matches": [item.to_dict() for item in matches],
                }
        if record is None:
            return {"success": False, "error": "Device not found.", "error_code": "DEVICE_NOT_FOUND"}
        renamed = self.device_manager.rename(record.device_id, new_name)
        if renamed is None:
            return {"success": False, "error": "Device not found.", "error_code": "DEVICE_NOT_FOUND"}
        self._append_log("DEVICE_RENAMED", device_id=renamed.device_id, name=renamed.name)
        return {"success": True, "device": renamed.to_dict()}

    def get_capabilities(self, device_or_target: str) -> dict[str, Any]:
        record = self.device_manager.get(str(device_or_target or "").strip())
        if record is None:
            matches = self.device_manager.resolve(device_or_target)
            if len(matches) == 1:
                record = matches[0]
            elif len(matches) > 1:
                return {
                    "success": False,
                    "error": "Multiple devices matched the request.",
                    "error_code": "MULTIPLE_DEVICES",
                    "matches": [item.to_dict() for item in matches],
                }
        if record is None:
            return {"success": False, "error": "Device not found.", "error_code": "DEVICE_NOT_FOUND"}
        return {
            "success": True,
            "device": record.to_dict(),
            "capabilities": list(record.capabilities),
            "permissions": list(record.permissions),
        }

    async def disconnect_device(self, device_or_target: str, *, reason: str = "Disconnected by Helios-Ai") -> dict[str, Any]:
        query = str(device_or_target or "").strip()
        matches = self.device_manager.resolve(query)
        record = None
        if self.device_manager.get(query):
            record = self.device_manager.get(query)
        elif len(matches) == 1:
            record = matches[0]
        elif len(matches) > 1:
            return {
                "success": False,
                "error": "Multiple devices matched the request.",
                "error_code": "MULTIPLE_DEVICES",
                "matches": [item.to_dict() for item in matches],
            }
        if record is None:
            return {"success": False, "error": "Device not found.", "error_code": "DEVICE_NOT_FOUND"}

        disconnected = False
        try:
            disconnected = await self.hub.close_device(record.device_id, reason=reason)
        except Exception:
            disconnected = False
        self.device_manager.mark_offline(record.device_id)
        self._append_log("DEVICE_DISCONNECTED", device_id=record.device_id, name=record.name, forced=disconnected)
        return {"success": True, "device": record.to_dict(), "disconnected": disconnected}

    async def reconnect_device(self, device_or_target: str) -> dict[str, Any]:
        query = str(device_or_target or "").strip()
        matches = self.device_manager.resolve(query)
        record = self.device_manager.get(query)
        if record is None and len(matches) == 1:
            record = matches[0]
        elif record is None and len(matches) > 1:
            return {
                "success": False,
                "error": "Multiple devices matched the request.",
                "error_code": "MULTIPLE_DEVICES",
                "matches": [item.to_dict() for item in matches],
            }
        if record is None:
            return {"success": False, "error": "Device not found.", "error_code": "DEVICE_NOT_FOUND"}
        state = await self.hub.get(record.device_id)
        if state is None:
            return {
                "success": False,
                "device": record.to_dict(),
                "error": f"Your {record.name} is currently offline.",
                "error_code": "DEVICE_OFFLINE",
            }
        self.device_manager.touch(record.device_id)
        self._append_log("DEVICE_RECONNECTED", device_id=record.device_id, name=record.name)
        return {"success": True, "device": record.to_dict(), "reconnected": True}

    def create_pairing_offer(self, *, device_name: str = "Unknown Device", platform: str = "unknown") -> dict[str, Any]:
        advertised_host = local_ip() if self.config.host in {"0.0.0.0", "::"} else self.config.host
        offer = self.pairing_manager.create_offer(advertised_host, self.config.port)
        self._append_log("PAIRING_REQUEST", device=device_name, platform=platform)
        return offer.to_dict()

    def list_pending_requests(self) -> list[dict[str, Any]]:
        return [
            {
                "pending_id": pending_id,
                "timestamp": item.get("timestamp", ""),
                "device_name": item.get("device_name", "Unknown Device"),
                "platform": item.get("platform", "unknown"),
                "os_version": item.get("os_version", ""),
                "agent_version": item.get("agent_version", ""),
                "capabilities": list(item.get("capabilities") or []),
                "permissions": list(item.get("permissions") or []),
                "ip": item.get("ip", ""),
            }
            for pending_id, item in self._pending_requests.items()
        ]

    async def approve_pending_request(self, pending_id: str) -> dict[str, Any]:
        item = self._pending_requests.pop(str(pending_id), None)
        if item is None:
            return {"success": False, "error": "Pending request not found."}
        websocket = item.get("websocket")
        if websocket is None:
            return {"success": False, "error": "Device is no longer connected."}

        record, secret = self.device_manager.create_from_pairing(
            name=str(item.get("device_name") or "Unknown Device"),
            platform=str(item.get("platform") or "unknown"),
            os_version=str(item.get("os_version") or ""),
            agent_version=str(item.get("agent_version") or ""),
            ip=str(item.get("ip") or ""),
            battery=item.get("battery"),
            capabilities=list(item.get("capabilities") or []),
            permissions=list(item.get("permissions") or []),
            metadata=dict(item.get("metadata") or {}),
        )
        await self.hub.register(websocket, record.device_id)
        self.device_manager.touch(record.device_id, ip=str(item.get("ip") or ""))
        self._append_log("PAIR_APPROVED", device=record.device_id, name=record.name, platform=record.platform)
        await websocket.send_json(
            build_message(
                ProtocolTypes.PAIR_APPROVED,
                {"device": record.to_dict(), "device_secret": secret},
                request_id=str(item.get("request_id") or ""),
            )
        )
        await websocket.send_json(build_message(ProtocolTypes.DEVICE_ONLINE, {"device": record.to_dict()}, request_id=str(item.get("request_id") or "")))
        return {"success": True, "device": record.to_dict()}

    def reject_pending_request(self, pending_id: str) -> bool:
        item = self._pending_requests.pop(str(pending_id), None)
        if item is None:
            return False
        websocket = item.get("websocket")
        if websocket is not None:
            try:
                asyncio.create_task(
                    websocket.send_json(
                        build_message(
                            ProtocolTypes.ERROR,
                            {"error": "Pairing request rejected by user."},
                            request_id=str(item.get("request_id") or ""),
                        )
                    )
                )
            except Exception:
                pass
        self._append_log("PAIR_REJECTED", pending_id=pending_id)
        return True

    async def revoke_device(self, device_or_target: str) -> dict[str, Any]:
        """Revoke a paired device by id or unambiguous name and cut its
        live socket. Explicit error codes; never a fake success."""
        query = str(device_or_target or "").strip()
        record = self.device_manager.get(query)
        if record is None:
            matches = self.device_manager.resolve(query)
            if len(matches) == 1:
                record = matches[0]
            elif len(matches) > 1:
                return {
                    "success": False,
                    "error": "Multiple devices matched the request.",
                    "error_code": "MULTIPLE_DEVICES",
                    "matches": [item.to_dict() for item in matches],
                }
        if record is None:
            return {"success": False, "error": "Device not found.", "error_code": "DEVICE_NOT_FOUND"}
        self.device_manager.revoke(record.device_id)
        disconnected = await self.hub.close_device(record.device_id, reason="Device revoked.")
        self._append_log("DEVICE_REVOKED", device_id=record.device_id, name=record.name)
        return {"success": True, "revoked": True, "disconnected": disconnected, "device": record.to_dict()}

    async def route_command(self, target: str, action: str, parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.command_router.route(target, action, parameters or {}, timeout=self.config.request_timeout_seconds)

    async def _pair_device(self, payload: dict[str, Any], websocket: WebSocket) -> dict[str, Any]:
        offer_token = str(payload.get("pairing_token") or "").strip()
        offer_code = str(payload.get("pairing_code") or "").strip()
        offer = self.pairing_manager.get_offer(offer_token) if offer_token else self.pairing_manager.get_offer_by_code(offer_code)
        if offer is None or not self.pairing_manager.consume(offer):
            return {"success": False, "error": "Invalid or expired pairing token."}

        device_name = str(payload.get("device_name") or "Unknown Device").strip()
        platform = str(payload.get("platform") or "unknown").strip()
        os_version = str(payload.get("os_version") or "")
        agent_version = str(payload.get("agent_version") or "")
        battery = payload.get("battery")
        raw_caps = payload.get("capabilities") or []
        raw_perms = payload.get("permissions") or []
        raw_meta = payload.get("metadata") or {}
        capabilities = [str(c) for c in raw_caps] if isinstance(raw_caps, list) else []
        permissions = [str(c) for c in raw_perms] if isinstance(raw_perms, list) else []
        metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        ip = websocket.client.host if websocket.client else ""
        record, secret = self.device_manager.create_from_pairing(
            name=device_name,
            platform=platform,
            os_version=os_version,
            agent_version=agent_version,
            ip=ip,
            battery=int(battery) if isinstance(battery, (int, float, str)) and str(battery).isdigit() else None,
            capabilities=capabilities,
            permissions=permissions,
            metadata=metadata,
        )
        self._append_log("PAIR_APPROVED", device=record.device_id, name=record.name, platform=record.platform)
        return {
            "success": True,
            "device": record.to_dict(),
            "device_secret": secret,
        }

    def _admin_token(self) -> str:
        return str(os.environ.get("HELIOS_GATEWAY_ADMIN_TOKEN") or self.config.admin_token or "")

    async def _require_admin(self, request: Request) -> None:
        expected = self._admin_token()
        if not expected:
            # Fail closed: no token configured, no control plane.
            raise HTTPException(status_code=503, detail="Gateway admin token is not configured.")
        supplied = request.headers.get("x-admin-token") or ""
        auth = request.headers.get("authorization") or ""
        if not supplied and auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
        if not supplied or not constant_time_equals(supplied, expected):
            raise HTTPException(status_code=401, detail="Admin authentication required.")

    def _build_app(self) -> FastAPI:
        app = FastAPI(docs_url=None, redoc_url=None)
        admin = [Depends(self._require_admin)]

        @app.get("/", response_class=HTMLResponse)
        @app.get("/mobile", response_class=HTMLResponse)
        async def mobile_companion():
            host = local_ip() if self.config.host in {"0.0.0.0", "::"} else self.config.host
            return HTMLResponse(get_mobile_portal_html(host_ip=host, port=self.config.port))

        @app.get("/health")
        async def health():
            return {"ok": True, "running": self.is_running(), "host": self.config.host, "port": self.config.port}

        @app.get("/gateway/info", dependencies=admin)
        async def info():
            return {
                "ok": True,
                "service": "Helios-Ai Connect",
                "host": self.config.host,
                "port": self.config.port,
                "advertise": self.config.advertise,
                "paired_devices": len(self.device_manager.list_devices()),
                "log_entries": len(self._log),
            }

        @app.get("/gateway/pair", dependencies=admin)
        async def get_pairing_offer():
            return self.create_pairing_offer()

        @app.get("/gateway/devices", dependencies=admin)
        async def list_devices():
            return {"ok": True, "devices": self.device_manager.list_devices()}

        @app.post("/gateway/devices/{device_id}/revoke", dependencies=admin)
        async def revoke_device(device_id: str):
            if not self.device_manager.revoke(device_id):
                return JSONResponse(
                    {"ok": False, "error": "Device not found.", "error_code": "DEVICE_NOT_FOUND"},
                    status_code=404,
                )
            # Close the live socket too: revocation must cut an already
            # connected device, not just future logins.
            disconnected = await self.hub.close_device(device_id, reason="Device revoked.")
            self._append_log("DEVICE_REVOKED", device_id=device_id)
            record = self.device_manager.get(device_id)
            return {
                "ok": True,
                "revoked": True,
                "disconnected": disconnected,
                "device": record.to_dict() if record else None,
            }

        @app.post("/gateway/devices/{device_id}/forget", dependencies=admin)
        async def forget_device(device_id: str):
            if not self.device_manager.remove(device_id):
                return JSONResponse(
                    {"ok": False, "error": "Device not found.", "error_code": "DEVICE_NOT_FOUND"},
                    status_code=404,
                )
            await self.hub.close_device(device_id, reason="Device forgotten.")
            self._append_log("DEVICE_FORGOTTEN", device_id=device_id)
            return {"ok": True}

        @app.get("/gateway/sync/sms", dependencies=admin)
        async def sync_sms():
            return {"ok": True, "messages": self.sync_store.sms()}

        @app.get("/gateway/sync/location", dependencies=admin)
        async def sync_location():
            return {"ok": True, "locations": self.sync_store.locations()}

        @app.get("/gateway/sync/calls", dependencies=admin)
        async def sync_calls():
            return {"ok": True, "calls": self.sync_store.calls()}

        @app.get("/gateway/logs", dependencies=admin)
        async def logs():
            return {"ok": True, "entries": self.log()}

        @app.post("/gateway/execute", dependencies=admin)
        async def execute_gateway_command(req: Request):
            try:
                body = await req.json()
            except Exception:
                return JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400)
            if not isinstance(body, dict):
                return JSONResponse({"ok": False, "error": "JSON body must be an object."}, status_code=400)
            target = body.get("device") or body.get("target") or "android"
            action = body.get("action")
            params = body.get("parameters") or {}
            result = await self.route_command(target, action, params)
            return result

        @app.get("/gateway/pending", dependencies=admin)
        async def pending_requests():
            return {"ok": True, "requests": self.list_pending_requests()}

        @app.post("/gateway/pending/{pending_id}/approve", dependencies=admin)
        async def approve_pending(pending_id: str):
            result = await self.approve_pending_request(pending_id)
            if not result.get("success"):
                return JSONResponse(result, status_code=404)
            return result

        @app.post("/gateway/pending/{pending_id}/reject", dependencies=admin)
        async def reject_pending(pending_id: str):
            if not self.reject_pending_request(pending_id):
                return JSONResponse({"ok": False, "error": "Pending request not found."}, status_code=404)
            return {"ok": True}

        @app.websocket("/ws")
        async def ws_endpoint(websocket: WebSocket):
            await websocket.accept()
            await self.hub.attach(websocket)
            device_id = ""
            try:
                while True:
                    raw = await websocket.receive_text()
                    try:
                        incoming = json.loads(raw)
                    except (ValueError, TypeError):
                        await websocket.send_json(build_message(ProtocolTypes.ERROR, {"error": "Invalid JSON."}))
                        continue
                    valid, error = validate_message(incoming)
                    if not valid:
                        await websocket.send_json(build_message(ProtocolTypes.ERROR, {"error": error}))
                        continue
                    msg_type = incoming["type"].strip().lower()
                    request_id = incoming["request_id"]
                    payload = incoming.get("payload") or {}
                    # An admin-approved pending request registers this socket
                    # from another task; pick that identity up here.
                    registered = await self.hub.device_id_for(websocket)
                    if registered:
                        device_id = registered
                    authenticated = bool(device_id) and registered == device_id

                    if msg_type == ProtocolTypes.PING:
                        await websocket.send_json(build_message(ProtocolTypes.PONG, {"status": "ok"}, request_id=request_id))
                        continue

                    if msg_type in (ProtocolTypes.HELLO, ProtocolTypes.AUTHENTICATE):
                        claimed_id = str(payload.get("device_id") or "").strip()
                        secret = str(payload.get("device_secret") or payload.get("secret") or "").strip()
                        if claimed_id and secret:
                            record, auth_error = self.device_manager.authenticate_with_status(
                                claimed_id,
                                secret,
                                ip=websocket.client.host if websocket.client else "",
                            )
                            if record is None:
                                device_id = ""
                                detail = {
                                    "DEVICE_REVOKED": "This device has been revoked. Re-pair it to restore access.",
                                    "DEVICE_EXPIRED": "This device's pairing has expired. Re-pair it to restore access.",
                                }.get(auth_error, "Authentication failed.")
                                await websocket.send_json(build_message(
                                    ProtocolTypes.ERROR,
                                    {"error": detail, "error_code": auth_error or "AUTH_FAILED"},
                                    request_id=request_id,
                                ))
                                continue
                            device_id = record.device_id
                            await self.hub.register(websocket, device_id)
                            self.device_manager.touch(device_id, ip=websocket.client.host if websocket.client else "")
                            self._append_log("DEVICE_CONNECTED", device_id=device_id, name=record.name)
                            await websocket.send_json(build_message(ProtocolTypes.DEVICE_ONLINE, {"device": record.to_dict()}, request_id=request_id))
                            await websocket.send_json(build_message(ProtocolTypes.CAPABILITIES, {"device_id": device_id, "capabilities": record.capabilities}, request_id=request_id))
                            continue
                        if msg_type == ProtocolTypes.AUTHENTICATE:
                            device_id = ""
                            await websocket.send_json(build_message(
                                ProtocolTypes.ERROR,
                                {"error": "Authentication failed.", "error_code": "AUTH_FAILED"},
                                request_id=request_id,
                            ))
                            continue
                        if payload.get("pairing_token") or payload.get("pairing_code"):
                            result = await self._pair_device(payload, websocket)
                            if result.get("success"):
                                device_id = result["device"]["device_id"]
                                await self.hub.register(websocket, device_id)
                                self.device_manager.touch(device_id, ip=websocket.client.host if websocket.client else "")
                            await websocket.send_json(build_message(ProtocolTypes.PAIR_APPROVED if result.get("success") else ProtocolTypes.ERROR, result, request_id=request_id))
                            continue
                        # No credentials and no pairing offer: queue for
                        # explicit admin approval. Never match by platform
                        # and never auto-approve.
                        raw_caps = payload.get("capabilities") or []
                        raw_perms = payload.get("permissions") or []
                        raw_meta = payload.get("metadata") or {}
                        pending_id = new_request_id()
                        self._pending_requests[pending_id] = {
                            "request_id": request_id,
                            "websocket": websocket,
                            "timestamp": now_iso(),
                            "device_name": str(payload.get("name") or payload.get("device_name") or "Unknown Device"),
                            "platform": str(payload.get("platform") or "unknown"),
                            "os_version": str(payload.get("os_version") or ""),
                            "agent_version": str(payload.get("agent_version") or ""),
                            "capabilities": [str(c) for c in raw_caps] if isinstance(raw_caps, list) else [],
                            "permissions": [str(c) for c in raw_perms] if isinstance(raw_perms, list) else [],
                            "battery": payload.get("battery") if isinstance(payload.get("battery"), int) else None,
                            "metadata": dict(raw_meta) if isinstance(raw_meta, dict) else {},
                            "ip": websocket.client.host if websocket.client else "",
                        }
                        self._append_log("PAIRING_PENDING", pending_id=pending_id, platform=str(payload.get("platform") or "unknown"))
                        await websocket.send_json(build_message(ProtocolTypes.ERROR, {"error": "Pairing approval required.", "pending_id": pending_id}, request_id=request_id))
                        continue

                    if msg_type == ProtocolTypes.PAIR_REQUEST:
                        result = await self._pair_device(payload, websocket)
                        if result.get("success"):
                            device_id = result["device"]["device_id"]
                            await self.hub.register(websocket, device_id)
                            self.device_manager.touch(device_id, ip=websocket.client.host if websocket.client else "")
                        await websocket.send_json(build_message(ProtocolTypes.PAIR_APPROVED if result.get("success") else ProtocolTypes.ERROR, result, request_id=request_id))
                        continue

                    if not authenticated:
                        await websocket.send_json(build_message(
                            ProtocolTypes.ERROR,
                            {"error": "Authentication required.", "error_code": "AUTH_REQUIRED"},
                            request_id=request_id,
                        ))
                        continue

                    access_error = self.device_manager.access_error(
                        self.device_manager.get(device_id)
                    )
                    if access_error:
                        detail = (
                            "This device has been revoked. Re-pair it to restore access."
                            if access_error == "DEVICE_REVOKED"
                            else "This device's pairing has expired. Re-pair it to restore access."
                        )
                        await websocket.send_json(build_message(
                            ProtocolTypes.ERROR,
                            {"error": detail, "error_code": access_error},
                            request_id=request_id,
                        ))
                        self.device_manager.mark_offline(device_id)
                        await self.hub.unregister(websocket)
                        device_id = ""
                        try:
                            await websocket.close(code=4003, reason=detail)
                        except Exception:
                            pass
                        break

                    if msg_type == ProtocolTypes.RESULT:
                        await self.hub.resolve_pending(device_id, request_id, payload)
                        continue

                    if msg_type == ProtocolTypes.ERROR:
                        await self.hub.reject_pending(device_id, request_id, str(payload.get("error") or "Unknown error"))
                        continue

                    if msg_type in (
                        ProtocolTypes.SMS_RECEIVED,
                        ProtocolTypes.LOCATION_UPDATE,
                        ProtocolTypes.CALL_SCREENED,
                    ):
                        # Authenticated devices only (gate above). The phone
                        # keeps the item queued until SYNC_ACK, so ack only
                        # after the record is stored; reject invalid payloads
                        # with ERROR so the phone drops + surfaces them
                        # instead of retrying a poison message forever.
                        fields, sync_error = validate_sync_payload(msg_type, payload)
                        if fields is None:
                            await websocket.send_json(
                                build_message(ProtocolTypes.ERROR, {"error": sync_error}, request_id=request_id)
                            )
                            continue
                        entry = self.sync_store.record(
                            msg_type, device_id, fields, request_id=request_id
                        )
                        if entry is None:
                            # Duplicate re-send after a lost ack: ack again
                            # so the phone clears its outbox, store nothing.
                            await websocket.send_json(
                                build_message(
                                    ProtocolTypes.SYNC_ACK,
                                    {"acked_type": msg_type, "duplicate": True},
                                    request_id=request_id,
                                )
                            )
                            continue
                        # Metadata only in the log: no SMS bodies, no numbers.
                        self._append_log(
                            "SYNC_" + msg_type.upper(),
                            device_id=device_id,
                            body_chars=len(fields["body"]) if msg_type == ProtocolTypes.SMS_RECEIVED else None,
                        )
                        hook = {
                            ProtocolTypes.SMS_RECEIVED: self.on_sms_received,
                            ProtocolTypes.LOCATION_UPDATE: self.on_location_update,
                            ProtocolTypes.CALL_SCREENED: self.on_call_screened,
                        }[msg_type]
                        if hook is not None:
                            try:
                                hook(entry)
                            except Exception:
                                pass
                        await websocket.send_json(
                            build_message(
                                ProtocolTypes.SYNC_ACK,
                                {"acked_type": msg_type},
                                request_id=request_id,
                            )
                        )
                        continue

                    if msg_type == ProtocolTypes.EVENT:
                        self._append_log("EVENT", device_id=device_id, payload=payload)
                        continue

                    if msg_type == ProtocolTypes.CHAT_MESSAGE:
                        if self.on_chat_message and payload.get("text"):
                            self.on_chat_message(payload.get("text"))
                        continue

                    if msg_type == ProtocolTypes.DEVICE_OFFLINE:
                        self.device_manager.mark_offline(device_id)
                        self._append_log("DEVICE_DISCONNECTED", device_id=device_id)
                        await self.hub.unregister(websocket)
                        device_id = ""
                        try:
                            await websocket.close(code=1000, reason="Device offline.")
                        except Exception:
                            pass
                        break

                    await websocket.send_json(build_message(ProtocolTypes.ERROR, {"error": f"Unsupported message type: {msg_type}."}, request_id=request_id))
            except WebSocketDisconnect:
                pass
            finally:
                detached = await self.hub.unregister(websocket)
                if detached:
                    self.device_manager.mark_offline(detached)
                    self._append_log("DEVICE_DISCONNECTED", device_id=detached)

        return app

    def broadcast_push_notification_threadsafe(self, message: str, target: str = "all") -> None:
        """Safely pushes notification to mobile companion websockets from any thread."""
        loop = getattr(self, "_loop", None)
        if not self._running or not loop or loop.is_closed():
            return
        payload = {
            "type": "notification",
            "request_id": f"notif-{new_request_id()}",
            "timestamp": now_iso(),
            "payload": {"message": message, "target": target}
        }
        try:
            asyncio.run_coroutine_threadsafe(self.hub.broadcast_notification(payload), loop)
        except Exception:
            pass

    async def serve(self) -> None:
        if not self.config.enabled:
            return
        self._running = True
        try:
            self._loop = asyncio.get_running_loop()
        except Exception:
            self._loop = None
        advertised = False
        if self.config.advertise:
            advertised = self.discovery.start(host=self.config.host, port=self.config.port, properties={"service": "helios-ai", "version": "1"})
        self._append_log("GATEWAY_STARTING", host=self.config.host, port=self.config.port, advertised=advertised)
        try:
            cfg = uvicorn.Config(
                self.app,
                host=self.config.host,
                port=self.config.port,
                log_level="warning",
                log_config=None,
                access_log=False,
            )
            self._server = uvicorn.Server(cfg)
            self._server.install_signal_handlers = lambda: None
            await self._server.serve()
        finally:
            self._server = None
            self._loop = None
            self.discovery.stop()
            self._running = False
