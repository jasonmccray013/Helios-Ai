from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .authentication import generate_device_id, generate_device_secret, hash_secret, constant_time_equals
from .models import DeviceRecord, iso_after, parse_iso
from .protocol import now_iso


#: Default lifetime of a paired-device credential: 90 days from pairing
#: (or from the legacy backfill below), after which the device must
#: re-pair. Configurable via ``device_ttl_seconds`` in the gateway config.
DEFAULT_DEVICE_TTL_SECONDS = 90 * 24 * 3600


class DeviceManager:
    def __init__(self, registry_path: Path, *, device_ttl_seconds: int = DEFAULT_DEVICE_TTL_SECONDS):
        self.registry_path = Path(registry_path)
        # A non-positive TTL would expire every device instantly; treat it
        # as "use the default" rather than silently disabling expiry.
        self.device_ttl_seconds = (
            int(device_ttl_seconds) if int(device_ttl_seconds or 0) > 0
            else DEFAULT_DEVICE_TTL_SECONDS
        )
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._devices: dict[str, DeviceRecord] = {}
        self.load()

    def load(self) -> None:
        with self._lock:
            if not self.registry_path.exists():
                self._devices = {}
                return
            try:
                raw = json.loads(self.registry_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("registry is not a JSON object")
                devices = raw.get("devices", raw)
                if not isinstance(devices, dict):
                    raise ValueError("registry devices is not a JSON object")
            except Exception:
                # Never load {} over a corrupt registry: quarantine the
                # file so paired devices can be recovered by hand instead
                # of being silently wiped by the next save().
                quarantine = self.registry_path.with_name(
                    f"{self.registry_path.name}.corrupt-{int(time.time())}"
                )
                try:
                    os.replace(self.registry_path, quarantine)
                except OSError:
                    pass
                self._devices = {}
                return
            self._devices = {}
            backfilled = False
            for device_id, item in devices.items():
                if not isinstance(item, dict):
                    continue
                record = DeviceRecord.from_dict(item)
                # Nothing is connected at load time; stale online state
                # from a previous run must not survive a restart.
                record.online = False
                record.connection_id = ""
                if parse_iso(record.expires_at) is None:
                    # Legacy record paired before expiry existed: give it
                    # a bounded lifetime from its pairing time (or from
                    # now when that is unknown) instead of a secret that
                    # never expires. A device paired long ago may already
                    # be past this and will get DEVICE_EXPIRED, then
                    # re-pair -- that is the intended fail-closed outcome.
                    paired = parse_iso(record.paired_at)
                    record.expires_at = iso_after(
                        self.device_ttl_seconds, start=paired
                    ) if paired else iso_after(self.device_ttl_seconds)
                    backfilled = True
                self._devices[device_id] = record
            if backfilled:
                self.save()

    def save(self) -> None:
        with self._lock:
            payload = {"devices": {device_id: record.to_storage_dict() for device_id, record in self._devices.items()}}
            tmp_path = self.registry_path.with_name(f".{self.registry_path.name}.tmp-{os.getpid()}")
            tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_path, self.registry_path)

    def list_devices(self) -> list[dict[str, Any]]:
        with self._lock:
            return [record.to_dict() for record in sorted(self._devices.values(), key=lambda item: (not item.online, item.name.lower()))]

    def get(self, device_id: str) -> DeviceRecord | None:
        with self._lock:
            return self._devices.get(str(device_id))

    def remove(self, device_id: str) -> bool:
        with self._lock:
            removed = self._devices.pop(str(device_id), None)
            if removed is None:
                return False
            self.save()
            return True

    def rename(self, device_id: str, new_name: str) -> DeviceRecord | None:
        with self._lock:
            record = self._devices.get(str(device_id))
            if record is None:
                return None
            record.name = str(new_name or "").strip() or record.name
            self.save()
            return record

    def revoke(self, device_id: str) -> bool:
        """Revoke a paired device. Idempotent; enforced on every auth and
        command route, and the gateway closes any live socket. The secret
        hash is kept so the legitimate holder gets an explicit
        DEVICE_REVOKED instead of an ambiguous auth failure."""
        with self._lock:
            record = self._devices.get(str(device_id))
            if record is None:
                return False
            if not record.revoked:
                record.revoked = True
                record.revoked_at = now_iso()
            record.online = False
            record.connection_id = ""
            record.last_seen = now_iso()
            self.save()
            return True

    def access_error(self, record: DeviceRecord | None) -> str:
        """Explicit error code if this record may not act, else ''."""
        if record is None:
            return "DEVICE_NOT_FOUND"
        if record.revoked:
            return "DEVICE_REVOKED"
        if parse_iso(record.expires_at) is None or record.is_expired():
            return "DEVICE_EXPIRED"
        return ""

    def create_from_pairing(
        self,
        *,
        name: str,
        platform: str,
        os_version: str = "",
        agent_version: str = "",
        ip: str = "",
        battery: int | None = None,
        capabilities: list[str] | None = None,
        permissions: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[DeviceRecord, str]:
        with self._lock:
            device_id = generate_device_id(platform, name)
            while device_id in self._devices:
                device_id = generate_device_id(platform, name)
            secret = generate_device_secret()
            record = DeviceRecord(
                device_id=device_id,
                name=name or "Unknown Device",
                platform=(platform or "unknown").lower(),
                os_version=os_version,
                agent_version=agent_version,
                ip=ip,
                online=False,
                last_seen=now_iso(),
                battery=battery,
                capabilities=list(capabilities or []),
                permissions=list(permissions or []),
                paired_at=now_iso(),
                expires_at=iso_after(self.device_ttl_seconds),
                secret_hash=hash_secret(secret),
                revoked=False,
                identity_fingerprint=hash_secret(f"{name}:{platform}:{os_version}:{secret}")[:16],
                metadata=dict(metadata or {}),
            )
            self._devices[device_id] = record
            self.save()
            return record, secret

    def authenticate_with_status(
        self, device_id: str, secret: str, *, ip: str = "", connection_id: str = ""
    ) -> tuple[DeviceRecord | None, str]:
        """Authenticate, returning (record, '') or (None, error_code).

        Revoked/expired are only revealed after the secret matches, so an
        unauthenticated caller cannot probe which device ids exist or
        what state they are in: a wrong secret is always AUTH_FAILED.
        """
        with self._lock:
            record = self._devices.get(str(device_id))
            if record is None or not record.secret_hash or not constant_time_equals(
                record.secret_hash, hash_secret(secret or "")
            ):
                return None, "AUTH_FAILED"
            error = self.access_error(record)
            if error:
                record.online = False
                record.connection_id = ""
                self.save()
                return None, error
            record.online = True
            record.last_seen = now_iso()
            record.ip = ip or record.ip
            record.connection_id = connection_id or record.connection_id
            self.save()
            return record, ""

    def authenticate(self, device_id: str, secret: str, *, ip: str = "", connection_id: str = "") -> DeviceRecord | None:
        record, _error = self.authenticate_with_status(
            device_id, secret, ip=ip, connection_id=connection_id
        )
        return record

    def mark_offline(self, device_id: str) -> None:
        with self._lock:
            record = self._devices.get(str(device_id))
            if record is None:
                return
            record.online = False
            record.last_seen = now_iso()
            record.connection_id = ""
            self.save()

    def touch(self, device_id: str, *, ip: str = "") -> None:
        with self._lock:
            record = self._devices.get(str(device_id))
            if record is None:
                return
            record.last_seen = now_iso()
            record.online = not self.access_error(record)
            if ip:
                record.ip = ip
            self.save()

    def update_capabilities(self, device_id: str, capabilities: list[str], permissions: list[str] | None = None) -> DeviceRecord | None:
        with self._lock:
            record = self._devices.get(str(device_id))
            if record is None:
                return None
            record.capabilities = list(dict.fromkeys(capabilities or []))
            if permissions is not None:
                record.permissions = list(dict.fromkeys(permissions or []))
            record.last_seen = now_iso()
            self.save()
            return record

    def resolve(self, query: str) -> list[DeviceRecord]:
        normalized = (query or "").strip().lower()
        if not normalized:
            return []
        with self._lock:
            matches = []
            for record in self._devices.values():
                name = record.name.lower()
                device_id = record.device_id.lower()
                platform = record.platform.lower()
                aliases = {name, device_id, platform}
                if any(token in normalized or normalized in token for token in aliases):
                    matches.append(record)
                    continue
                if "phone" in normalized and platform in {"android", "ios"}:
                    matches.append(record)
                elif "tablet" in normalized and "tablet" in name:
                    matches.append(record)
                elif any(term in normalized for term in ("pc", "laptop", "computer", "windows")) and platform in {"windows", "desktop", "pc"}:
                    matches.append(record)
            return matches
