from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_iso(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp; naive values are treated as UTC."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def iso_after(seconds: float, *, start: datetime | None = None) -> str:
    base = start or datetime.now(timezone.utc)
    return (base + timedelta(seconds=float(seconds))).isoformat()


@dataclass(slots=True)
class PairingOffer:
    service: str
    host: str
    port: int
    pairing_token: str
    pairing_code: str
    expires_at: float
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "host": self.host,
            "port": self.port,
            "pairing_token": self.pairing_token,
            "pairing_code": self.pairing_code,
            "expires": int(max(0, self.expires_at - datetime.now(timezone.utc).timestamp())),
            "created_at": self.created_at,
        }


@dataclass(slots=True)
class DeviceRecord:
    device_id: str
    name: str
    platform: str
    os_version: str = ""
    agent_version: str = ""
    ip: str = ""
    online: bool = False
    last_seen: str = ""
    battery: int | None = None
    capabilities: list[str] = field(default_factory=list)
    permissions: list[str] = field(default_factory=list)
    paired_at: str = ""
    # Absolute expiry of the pairing credential (ISO-8601 UTC). Empty only
    # for legacy records; DeviceManager backfills those on load so no
    # paired device keeps a non-expiring secret.
    expires_at: str = ""
    secret_hash: str = ""
    revoked: bool = False
    revoked_at: str = ""
    connection_id: str = ""
    identity_fingerprint: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def is_expired(self, now: datetime | None = None) -> bool:
        """True once the pairing credential's absolute expiry has passed.

        A missing/unparseable expiry is NOT treated as expired here;
        DeviceManager backfills legacy records on load, and authentication
        fails closed separately if no expiry is recorded.
        """
        expiry = parse_iso(self.expires_at)
        if expiry is None:
            return False
        return expiry <= (now or datetime.now(timezone.utc))

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "name": self.name,
            "platform": self.platform,
            "os_version": self.os_version,
            "agent_version": self.agent_version,
            "ip": self.ip,
            "online": self.online,
            "last_seen": self.last_seen,
            "battery": self.battery,
            "capabilities": list(self.capabilities),
            "permissions": list(self.permissions),
            "paired_at": self.paired_at,
            "expires_at": self.expires_at,
            "expired": self.is_expired(),
            "revoked": self.revoked,
            "revoked_at": self.revoked_at,
            "connection_id": self.connection_id,
            "metadata": dict(self.metadata),
        }

    def to_storage_dict(self) -> dict[str, Any]:
        """Full record for the on-disk registry only; never send to clients."""
        data = self.to_dict()
        data["secret_hash"] = self.secret_hash
        data["identity_fingerprint"] = self.identity_fingerprint
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DeviceRecord":
        return cls(
            device_id=str(data.get("device_id", "")),
            name=str(data.get("name", "Unknown Device")),
            platform=str(data.get("platform", "unknown")),
            os_version=str(data.get("os_version", "")),
            agent_version=str(data.get("agent_version", "")),
            ip=str(data.get("ip", "")),
            online=bool(data.get("online", False)),
            last_seen=str(data.get("last_seen", "")),
            battery=data.get("battery"),
            capabilities=list(data.get("capabilities") or []),
            permissions=list(data.get("permissions") or []),
            paired_at=str(data.get("paired_at", "")),
            expires_at=str(data.get("expires_at", "")),
            secret_hash=str(data.get("secret_hash", "")),
            revoked=bool(data.get("revoked", False)),
            revoked_at=str(data.get("revoked_at", "")),
            connection_id=str(data.get("connection_id", "")),
            identity_fingerprint=str(data.get("identity_fingerprint", "")),
            metadata=dict(data.get("metadata") or {}),
        )
