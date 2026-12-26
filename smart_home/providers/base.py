from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ProviderField:
    key: str
    label: str
    placeholder: str = ""
    secret: bool = False


class SmartHomeProvider:
    key = "base"
    name = "Base Provider"
    available = True
    coming_soon = False

    def auth_fields(self) -> list[ProviderField]:
        return []

    def authenticate(self, credentials: dict[str, Any]) -> dict[str, Any]:
        return {"account_label": self.name, "credentials": credentials}

    def discover_devices(self, credentials: dict[str, Any]) -> list[dict[str, Any]]:
        return []

    def disconnect(self, credentials: dict[str, Any]) -> bool:
        return True

    def execute(self, device: dict[str, Any], action: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Run a device action.

        A provider that re-reads device state after the command MUST say so
        with ``"state_reread": True`` and report the observed ``is_on`` /
        ``traits``; the service then verifies the request against that
        observation.  Without it, the service falls back to ``get_status``
        and otherwise reports the outcome as unverified — the returned
        ``detail`` alone is never treated as proof.
        """
        traits = dict(device.get("traits") or {})
        if action == "power":
            return {"is_on": bool(payload.get("is_on")), "traits": traits, "detail": f"{device['name']} power updated."}
        return {"is_on": bool(device.get("is_on")), "traits": traits, "detail": f"{device['name']} updated."}

    def get_status(self, device: dict[str, Any]) -> dict[str, Any]:
        """Availability, plus observed ``is_on``/``traits`` when the provider
        can actually read state back.  The base implementation cannot, and
        the service detects that (it compares against this method) instead
        of mistaking "available" for a state confirmation."""
        return {"online": True, "detail": f"{device['name']} available."}
