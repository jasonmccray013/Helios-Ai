from __future__ import annotations

import asyncio
from typing import Any

from .capability_manager import CapabilityManager
from .device_manager import DeviceManager
from .protocol import ProtocolTypes, build_message, new_request_id
from .websocket import ConnectionHub


#: Actions the gateway refuses outright, before any device lookup.
#: unlock_phone is deliberately NOT implemented (see README "Security
#: notes"): it would require storing the phone's lock PIN on the desktop
#: and replaying it over a plaintext LAN socket via accessibility
#: automation, which weakens the phone's lock screen to the strength of
#: LAN access. Refusing here means no client build can re-enable it by
#: advertising the capability.
REFUSED_ACTIONS = {
    "unlock_phone": (
        "Remote phone unlock is not implemented: it would require storing "
        "and replaying the lock-screen PIN, which weakens device security. "
        "Unlock the phone on the phone."
    ),
}


class CommandRouter:
    def __init__(self, device_manager: DeviceManager, hub: ConnectionHub, capability_manager: CapabilityManager):
        self.device_manager = device_manager
        self.hub = hub
        self.capability_manager = capability_manager

    async def route(self, target: str, action: str, parameters: dict[str, Any] | None = None, *, timeout: float = 30.0) -> dict[str, Any]:
        parameters = dict(parameters or {})
        refused = REFUSED_ACTIONS.get(str(action or "").strip().lower())
        if refused:
            return {
                "success": False,
                "device": target,
                "action": action,
                "error": refused,
                "error_code": "NOT_IMPLEMENTED",
            }
        matches = self.device_manager.resolve(target)
        if not matches:
            return {
                "success": False,
                "device": target,
                "action": action,
                "error": f"No device matches '{target}'.",
                "error_code": "DEVICE_NOT_FOUND",
            }
        if len(matches) > 1:
            return {
                "success": False,
                "device": target,
                "action": action,
                "error": "Multiple devices matched the request.",
                "error_code": "MULTIPLE_DEVICES",
                "matches": [item.to_dict() for item in matches],
            }
        device = matches[0]
        access_error = self.device_manager.access_error(device)
        if access_error:
            detail = (
                f"Device '{device.name}' has been revoked. Re-pair it to restore access."
                if access_error == "DEVICE_REVOKED"
                else f"Pairing for '{device.name}' expired at {device.expires_at}. Re-pair it to restore access."
            )
            return {
                "success": False,
                "device": device.device_id,
                "action": action,
                "error": detail,
                "error_code": access_error,
                "expires_at": device.expires_at,
                "revoked_at": device.revoked_at,
            }
        conn = await self.hub.get(device.device_id)
        if not device.online and conn is None:
            return {
                "success": False,
                "device": device.device_id,
                "action": action,
                "error": f"Your {device.name} is currently offline.",
                "error_code": "DEVICE_OFFLINE",
            }

        required = parameters.pop("required_capabilities", [])
        missing = self.capability_manager.missing(device.capabilities, required)
        if missing:
            return {
                "success": False,
                "device": device.device_id,
                "action": action,
                "error": f"That device does not support: {', '.join(missing)}.",
                "error_code": "CAPABILITY_MISSING",
                "missing": missing,
            }

        request_id = new_request_id()
        payload = {
            "device": device.device_id,
            "action": action,
            "parameters": parameters,
        }
        message = build_message(ProtocolTypes.EXECUTE, payload, request_id=request_id)
        future = await self.hub.set_pending(device.device_id, request_id)
        try:
            sent = await self.hub.send_to_device(device.device_id, message)
        except Exception:
            sent = False
        if not sent:
            await self.hub.discard_pending(device.device_id, request_id)
            if not future.done():
                future.cancel()
            return {
                "success": False,
                "device": device.device_id,
                "action": action,
                "request_id": request_id,
                "error": f"Your {device.name} is currently offline.",
                "error_code": "DEVICE_OFFLINE",
            }
        try:
            result = await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            return {
                "success": False,
                "device": device.device_id,
                "action": action,
                "request_id": request_id,
                "error": f"Timed out waiting for {device.name}.",
                "error_code": "TIMEOUT",
            }
        except Exception as exc:
            return {
                "success": False,
                "device": device.device_id,
                "action": action,
                "request_id": request_id,
                "error": str(exc),
                "error_code": "ROUTER_ERROR",
            }
        finally:
            await self.hub.discard_pending(device.device_id, request_id)
        if isinstance(result, dict):
            result.setdefault("success", True)
            result.setdefault("device", device.device_id)
            result.setdefault("action", action)
            result.setdefault("request_id", request_id)
            return result
        return {
            "success": True,
            "device": device.device_id,
            "action": action,
            "request_id": request_id,
            "data": result,
        }
