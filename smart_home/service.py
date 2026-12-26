from __future__ import annotations

import importlib.util
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .providers.base import ProviderField, SmartHomeProvider
from .providers.builtin import built_in_provider_classes
from .storage import BASE_DIR, SmartHomeStorage


@dataclass(frozen=True)
class PlatformInfo:
    key: str
    name: str
    available: bool
    coming_soon: bool
    auth_fields: list[ProviderField]


class ProviderRegistry:
    def __init__(self):
        self._providers: dict[str, type[SmartHomeProvider]] = {}
        self._load_builtins()
        self._load_external_plugins()

    def _load_builtins(self) -> None:
        for provider_cls in built_in_provider_classes():
            self._providers[provider_cls.key] = provider_cls

    def _load_external_plugins(self) -> None:
        plugins_dir = BASE_DIR / "smart_home" / "providers" / "plugins"
        if not plugins_dir.exists():
            return
        for path in plugins_dir.glob("*.py"):
            try:
                spec = importlib.util.spec_from_file_location(f"smart_home_plugin_{path.stem}", path)
                if not spec or not spec.loader:
                    continue
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                register = getattr(module, "register", None)
                if callable(register):
                    for provider_cls in register() or []:
                        if isinstance(provider_cls, type) and issubclass(provider_cls, SmartHomeProvider):
                            self._providers[provider_cls.key] = provider_cls
            except Exception:
                continue

    def get(self, key: str) -> SmartHomeProvider:
        provider_cls = self._providers[key]
        return provider_cls()

    def platforms(self) -> list[PlatformInfo]:
        results = []
        for key, provider_cls in self._providers.items():
            provider = provider_cls()
            results.append(
                PlatformInfo(
                    key=key,
                    name=provider.name,
                    available=bool(provider.available),
                    coming_soon=bool(provider.coming_soon),
                    auth_fields=provider.auth_fields(),
                )
            )
        results.sort(key=lambda item: item.name.lower())
        return results


# ---------------------------------------------------------------------------
# Post-action verification: a command being accepted is not the same as the
# device reaching the requested state.  execute_device_action compares the
# expected state against a re-read (the provider's own post-command re-read
# when it does one, otherwise get_status) and reports verified / unverified
# / failed.  Stored device state is only ever written from observed state,
# never from the claim.
# ---------------------------------------------------------------------------

_STATE_KEYS = ("brightness", "speed", "temperature", "color_temp_kelvin",
               "mode", "light_mode", "hvac_mode", "state", "sleep", "led",
               "timer_hours", "percentage")
_MODE_ALIASES = ("mode", "light_mode", "hvac_mode", "state")
_TOLERANCES = {"brightness": 2, "speed": 0, "temperature": 0.6,
               "color_temp_kelvin": 50, "percentage": 2}


def _expected_state(action: str, payload: dict[str, Any],
                    device: dict[str, Any]) -> dict[str, Any]:
    payload = payload or {}
    if action == "power":
        return {"is_on": bool(payload.get("is_on"))} if "is_on" in payload else {}
    if action == "toggle":
        return {"is_on": not bool(device.get("is_on"))}
    if action in ("brightness", "speed", "sleep", "led"):
        return {action: payload[action]} if action in payload else {}
    if action == "timer":
        return {"timer_hours": payload["timer"]} if "timer" in payload else {}
    if action == "temperature":
        if "temperature" not in payload:
            return {}
        value = payload["temperature"]
        # Lights take colour temperature in Kelvin; climate takes degrees.
        if isinstance(value, (int, float)) and value > 100:
            return {"color_temp_kelvin": value}
        return {"temperature": value}
    if action == "mode":
        return {"mode": payload["mode"]} if "mode" in payload else {}
    return {}  # restart and anything else: no state to compare


def _observed_state(source: dict[str, Any]) -> dict[str, Any]:
    observed: dict[str, Any] = {}
    if isinstance(source.get("is_on"), bool):
        observed["is_on"] = source["is_on"]
    traits = source.get("traits") if isinstance(source.get("traits"), dict) else {}
    for key in _STATE_KEYS:
        if key in traits and traits[key] is not None:
            observed[key] = traits[key]
        elif key in source and source[key] is not None:
            observed[key] = source[key]
    return observed


def _state_matches(key: str, expected: Any, observed: dict[str, Any]) -> bool | None:
    """True/False when comparable, None when the re-read says nothing."""
    candidates = _MODE_ALIASES if key == "mode" else (key,)
    for candidate in candidates:
        if candidate not in observed:
            continue
        actual = observed[candidate]
        if isinstance(expected, bool) or isinstance(actual, bool):
            return bool(expected) == bool(actual)
        if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
            return abs(float(expected) - float(actual)) <= _TOLERANCES.get(key, 0)
        return str(expected).strip().lower() == str(actual).strip().lower()
    return None


def _compare_state(expected: dict[str, Any], observed: dict[str, Any],
                   method: str, attempts: int = 1) -> dict[str, Any]:
    if not expected:
        return {"status": "unverified", "method": method,
                "detail": "this action has no device state that can be re-read",
                "expected": expected, "observed": observed, "attempts": attempts}
    verdicts = {key: _state_matches(key, value, observed)
                for key, value in expected.items()}
    if any(v is False for v in verdicts.values()):
        return {"status": "failed", "method": method,
                "detail": "device state after the command does not match the request",
                "expected": expected, "observed": observed, "attempts": attempts}
    if all(v is True for v in verdicts.values()):
        return {"status": "verified", "method": method,
                "detail": "device re-read confirms the requested state",
                "expected": expected, "observed": observed, "attempts": attempts}
    return {"status": "unverified", "method": method,
            "detail": "the re-read did not report the requested state fields",
            "expected": expected, "observed": observed, "attempts": attempts}


def _worst_verification(verifications: list[dict[str, Any]]) -> dict[str, Any]:
    if not verifications:
        return {"status": "unverified", "method": "device_state_reread",
                "detail": "no device action was verified",
                "expected": None, "observed": None, "attempts": 0}
    rank = {"failed": 0, "unverified": 1, "verified": 2, "not_applicable": 3}
    worst = min(verifications, key=lambda v: rank.get(v.get("status"), 1))
    counts: dict[str, int] = {}
    for v in verifications:
        counts[v.get("status", "unverified")] = counts.get(v.get("status", "unverified"), 0) + 1
    return {**worst, "detail": f"{worst.get('detail', '')} "
            f"({', '.join(f'{n} {k}' for k, n in sorted(counts.items()))})",
            "observed": {"devices": len(verifications), **counts}}


class SmartHomeService:
    def __init__(self, storage: SmartHomeStorage | None = None,
                 verification_sleeper=None):
        self._storage = storage or SmartHomeStorage()
        self._registry = ProviderRegistry()
        self._verification_sleeper = verification_sleeper or time.sleep

    def list_platforms(self) -> list[PlatformInfo]:
        return self._registry.platforms()

    def auth_fields_for(self, provider_key: str) -> list[ProviderField]:
        return self._registry.get(provider_key).auth_fields()

    def preview_discovery(self, provider_key: str, credentials: dict[str, Any]) -> dict[str, Any]:
        provider = self._registry.get(provider_key)
        auth = provider.authenticate(credentials)
        devices = provider.discover_devices(auth["credentials"])
        return {"account_label": auth["account_label"], "credentials": auth["credentials"], "devices": devices}

    def connect_devices(self, provider_key: str, account_label: str, credentials: dict[str, Any],
                        external_ids: list[str]) -> list[dict[str, Any]]:
        provider = self._registry.get(provider_key)
        auth = provider.authenticate(credentials)
        discovered = provider.discover_devices(auth["credentials"])
        selected = [device for device in discovered if str(device["external_id"]) in set(external_ids)]
        if not selected:
            return []
        account_id = self._storage.save_provider_account(provider_key, account_label or auth["account_label"], auth["credentials"])
        self._storage.save_devices(account_id, provider_key, selected)
        self._storage.log_activity(provider.name, f"Connected {len(selected)} device(s).")
        return self.list_devices()

    def list_devices(self, search: str = "", room: str = "") -> list[dict[str, Any]]:
        return self._storage.list_devices(search, room)

    def recent_activity(self, limit: int = 10) -> list[dict[str, Any]]:
        return self._storage.recent_activity(limit)

    def device_count(self) -> int:
        return self._storage.count_devices()

    def get_device(self, device_id: str) -> dict[str, Any] | None:
        return self._storage.get_device(device_id)

    def execute_device_action(self, device_id: str, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        device = self._storage.get_device(device_id)
        if not device:
            raise ValueError("Device not found.")
        provider = self._registry.get(device["provider_key"])
        account = self._storage.get_provider_account(device["provider_account_id"])
        runtime_device = dict(device)
        runtime_device["provider_credentials"] = (account or {}).get("credentials", {})
        result = provider.execute(runtime_device, action, payload) or {}
        verification, observed = self._verify_device_action(
            provider, runtime_device, action, payload or {}, result)
        name = str(device.get("name") or "Device")
        if verification["status"] == "verified":
            detail = str(result.get("detail") or f"{name} updated.")
        elif verification["status"] == "failed":
            detail = (f"{name}: command sent, but the device still reports "
                      f"{verification['observed']} (expected {verification['expected']}).")
        else:
            detail = (f"{name}: command sent, but the new state is unconfirmed — "
                      f"{verification['detail']}.")
        if observed is not None:
            # Only observed state is stored.  An unverified claim must not
            # overwrite what the device last actually reported.
            traits = dict(result.get("traits") or {})
            if not result.get("state_reread"):
                traits = {**(device.get("traits") or {}),
                          **{k: v for k, v in observed.items() if k != "is_on"}}
            self._storage.update_device(
                device_id,
                is_on=observed.get("is_on", result.get("is_on")),
                traits=traits,
            )
        self._storage.log_activity(name, detail)
        updated = self._storage.get_device(device_id)
        return {"device": updated, "detail": detail, "verification": verification}

    def _verify_device_action(self, provider, runtime_device, action, payload,
                              result) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Compare expected state with a re-read.  Returns (verification,
        observed-or-None); observed is None when nothing was re-read, in
        which case stored state is left untouched."""
        expected = _expected_state(action, payload, runtime_device)
        if result.get("state_reread"):
            observed = _observed_state(result)
            verification = _compare_state(expected, observed, "provider_state_reread")
            if verification["status"] != "failed":
                return verification, observed
            # A mismatch may just be propagation lag; one status re-read
            # settles it before declaring failure.
            retry = self._status_reread(provider, runtime_device)
            if retry is None:
                return verification, observed
            self._verification_sleeper(0.5)
            retry = self._status_reread(provider, runtime_device)
            if retry is None:
                return verification, observed
            return _compare_state(expected, retry, "status_reread", attempts=2), retry
        observed = self._status_reread(provider, runtime_device)
        if observed is None:
            return ({"status": "unverified", "method": "device_state_reread",
                     "detail": "the provider does not report device state back",
                     "expected": expected, "observed": None, "attempts": 1}, None)
        verification = _compare_state(expected, observed, "status_reread")
        if verification["status"] == "failed":
            self._verification_sleeper(0.5)
            retry = self._status_reread(provider, runtime_device)
            if retry is not None:
                return _compare_state(expected, retry, "status_reread", attempts=2), retry
        return verification, observed

    def _status_reread(self, provider, runtime_device) -> dict[str, Any] | None:
        """Fresh state via get_status, or None when the provider has no
        real status read (the base class only echoes availability)."""
        if type(provider).get_status is SmartHomeProvider.get_status:
            return None
        try:
            status = provider.get_status(runtime_device) or {}
        except Exception:
            return None
        if not isinstance(status, dict):
            return None
        observed = _observed_state(status)
        return observed or None

    def rename_device(self, device_id: str, new_name: str) -> None:
        device = self._storage.get_device(device_id)
        if not device:
            raise ValueError("Device not found.")
        self._storage.update_device(device_id, name=new_name.strip() or device["name"])
        self._storage.log_activity(device["name"], f"Renamed to {new_name.strip() or device['name']}.")

    def forget_device(self, device_id: str) -> None:
        device = self._storage.get_device(device_id)
        if not device:
            return
        self._storage.forget_device(device_id)
        self._storage.log_activity(device["name"], "Device forgotten.")

    def restart_device(self, device_id: str) -> bool:
        device = self._storage.get_device(device_id)
        if not device:
            raise ValueError("Device not found.")
        provider = self._registry.get(device["provider_key"])
        account = self._storage.get_provider_account(device["provider_account_id"])
        runtime_device = dict(device)
        runtime_device["provider_credentials"] = (account or {}).get("credentials", {})
        try:
            result = provider.execute(runtime_device, "restart", {})
        except Exception as exc:
            # Never log a restart that did not happen (e.g. Home Assistant
            # entities have no restart service).
            self._storage.log_activity(device["name"], f"Restart failed: {exc}")
            return False
        self._storage.log_activity(
            device["name"],
            str(result.get("detail") or "Restart command sent.")
            + " (unverified: a restart cannot be confirmed until the device returns)",
        )
        return True

    def voice_state_for_command(self, command: str) -> list[tuple[str, str]]:
        text = (command or "").strip()
        if not text:
            return [("Idle", "Waiting for wake word.")]
        return [
            ("Listening", text),
            ("Thinking", "Understanding command"),
            ("Executing", "Applying device action"),
            ("Completed", "Done"),
        ]

    def home_status(self) -> dict[str, Any]:
        devices = self.list_devices()
        return {
            "connected": len(devices) > 0,
            "device_count": len(devices),
            "time_ms": int(time.time() * 1000),
        }

    def execute_command(self, command: str) -> dict[str, Any]:
        text = self._normalize(command)
        if not text:
            raise ValueError("Smart home command is empty.")

        devices = self.list_devices()
        if not devices:
            raise ValueError("No smart home devices are connected yet.")

        action = self._guess_action(text)
        if not action:
            raise ValueError("I couldn't understand the smart home action.")

        # detect repeat/sequence patterns like "off and on 5 times"
        repeat_count = 1
        sequence_mode = None
        if "times" in text:
            num = self._extract_number(text)
            if num and num > 0:
                repeat_count = num
        # if user asks to "off and on" or "on and off", we'll perform power cycles
        if re.search(r"\b(off|turn off|switch off)\b.*\band\b.*\b(on|turn on|switch on)\b", text) or re.search(r"\b(on|turn on|switch on)\b.*\band\b.*\b(off|turn off|switch off)\b", text):
            sequence_mode = "power_cycle"

        targets = self._select_targets(text, devices)
        if not targets:
            raise ValueError("I couldn't find a matching smart home device.")

        results: list[str] = []
        verifications: list[dict[str, Any]] = []
        for device in targets:
            device_id = str(device["id"])
            # handle sequence mode: power cycling
            if sequence_mode == "power_cycle":
                failures = 0
                cycle_verifications: list[dict[str, Any]] = []
                for i in range(repeat_count):
                    try:
                        # off
                        off = self.execute_device_action(device_id, "power", {"is_on": False})
                        cycle_verifications.append(off.get("verification") or {})
                        time.sleep(0.3)
                        # on
                        on = self.execute_device_action(device_id, "power", {"is_on": True})
                        cycle_verifications.append(on.get("verification") or {})
                        time.sleep(0.3)
                    except Exception:
                        failures += 1
                verifications.extend(cycle_verifications)
                cycle_status = _worst_verification(cycle_verifications)["status"] \
                    if cycle_verifications else "failed"
                if failures or cycle_status == "failed":
                    results.append(
                        f"Power-cycling {device.get('name')} failed "
                        f"{failures} of {repeat_count} time(s)"
                        + ("; device state did not follow the cycle"
                           if cycle_status == "failed" and not failures else "")
                    )
                elif cycle_status == "unverified":
                    results.append(
                        f"Power-cycle commands sent to {device.get('name')} "
                        f"{repeat_count} time(s), but the device state is unconfirmed"
                    )
                else:
                    results.append(f"Power-cycled {device.get('name')} {repeat_count} time(s)")
                continue

            # normal / repeated toggle if requested
            if repeat_count > 1 and action in ("power", "toggle"):
                for i in range(repeat_count):
                    # Re-read the device each round: toggling from the stale
                    # snapshot would send the same state every time.
                    current = self._storage.get_device(device_id) or device
                    payload = self._payload_for_device_action(text, current, action)
                    if action == "toggle":
                        payload = {"is_on": not bool(current.get("is_on"))}
                        action_name = "power"
                    else:
                        action_name = action
                    try:
                        response = self.execute_device_action(device_id, action_name, payload)
                        results.append(str(response.get("detail") or "Device updated."))
                        verifications.append(response.get("verification") or {})
                    except Exception:
                        results.append("Device action failed")
                        verifications.append({"status": "failed",
                                              "method": "device_state_reread",
                                              "detail": "device action raised"})
                    time.sleep(0.2)
                continue

            payload = self._payload_for_device_action(text, device, action)
            if action == "toggle":
                payload = {"is_on": not bool(device.get("is_on"))}
                action_name = "power"
            else:
                action_name = action
            response = self.execute_device_action(device_id, action_name, payload)
            results.append(str(response.get("detail") or "Device updated."))
            verifications.append(response.get("verification") or {})

        detail = " ".join(results)
        return {
            "action": action,
            "targets": [str(device.get("name", "")) for device in targets],
            "detail": detail,
            "count": len(targets),
            "verification": _worst_verification(verifications),
            "verifications": verifications,
        }

    def _normalize(self, text: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s%]", " ", (text or "").lower())).strip()

    def _guess_action(self, text: str) -> str | None:
        if any(word in text for word in ("restart", "reboot", "restart device", "reboot device")):
            return "restart"
        if "toggle" in text:
            return "toggle"
        if any(word in text for word in ("turn on", "switch on", "power on", "open", "start ", "activate", "enable")):
            return "power"
        if any(word in text for word in ("turn off", "switch off", "power off", "close", "stop ", "deactivate", "disable")):
            return "power"
        if any(word in text for word in ("speed", "fan speed")):
            return "speed"
        if any(word in text for word in ("brightness", "brighten", "dim", "light level")):
            return "brightness"
        if any(word in text for word in ("temperature", "color temp", "colour temp", "warmth")):
            return "temperature"
        if any(word in text for word in ("mode", "effect")):
            return "mode"
        # Fallback: if the text contains isolated 'on' or 'off', treat as power action
        if re.search(r"\b(on|off)\b", text):
            return "power"
        return None

    def _select_targets(self, text: str, devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
        normalized = self._normalize(text)
        if any(phrase in normalized for phrase in ("all devices", "everything", "whole house", "entire home", "all home", "switch everything", "turn everything")):
            return list(devices)

        room_hits = []
        for room in sorted({str(device.get("room", "")).strip() for device in devices if device.get("room")}, key=len, reverse=True):
            room_norm = self._normalize(room)
            if room_norm and room_norm in normalized:
                room_hits.append(room)
        if room_hits:
            room_set = {self._normalize(room) for room in room_hits}
            room_devices = [device for device in devices if self._normalize(str(device.get("room", ""))) in room_set]
            if room_devices:
                return room_devices

        name_matches = [
            device for device in devices
            if any(
                self._normalize(str(device.get(field, ""))) in normalized
                for field in ("name", "manufacturer", "external_id")
            )
        ]
        if name_matches:
            return name_matches

        type_hits = {
            "fan": ("fan", "ceiling fan", "table fan"),
            "light": ("light", "lights", "bulb", "lamp"),
            "plug": ("plug", "socket", "switch", "outlet"),
            # Climate entities (e.g. Home Assistant) are stored as "ac".
            "ac": ("thermostat", "climate", "air conditioner", "hvac"),
        }
        type_devices = []
        for device_type, keywords in type_hits.items():
            if any(word in normalized for word in keywords):
                type_devices.extend([device for device in devices if str(device.get("device_type", "")).lower() == device_type])
        if type_devices:
            return self._unique_devices(type_devices)

        if len(devices) == 1:
            return list(devices)
        return []

    def _payload_for_device_action(self, text: str, device: dict[str, Any], action: str) -> dict[str, Any]:
        normalized = self._normalize(text)
        if action == "power":
            if any(word in normalized for word in ("turn on", "switch on", "power on", "start", "activate", "enable")):
                return {"is_on": True}
            if any(word in normalized for word in ("turn off", "switch off", "power off", "close", "stop", "deactivate", "disable")):
                return {"is_on": False}
            return {"is_on": not bool(device.get("is_on"))}

        number = self._extract_number(normalized)
        if action == "speed":
            # detect keywords for max/min
            if "max" in normalized or "maximum" in normalized or "highest" in normalized:
                return {"speed": 6}
            if "min" in normalized or "lowest" in normalized or "lowest speed" in normalized:
                return {"speed": 1}
            return {"speed": max(1, min(6, number or self._infer_current_speed(device)))}
        if action == "brightness":
            return {"brightness": max(1, min(100, number or self._infer_current_brightness(device)))}
        if action == "temperature":
            return {"temperature": max(16, min(30, number or 24))}
        if action == "mode":
            mode = "Cool" if "cool" in normalized else "Auto"
            return {"mode": mode}
        if action == "restart":
            return {}
        return {}

    def _extract_number(self, text: str) -> int | None:
        match = re.search(r"\b(\d{1,3})\b", text)
        if match:
            try:
                return int(match.group(1))
            except Exception:
                return None
        return None

    def _infer_current_speed(self, device: dict[str, Any]) -> int:
        traits = device.get("traits") or {}
        for key in ("speed", "last_recorded_speed"):
            value = traits.get(key)
            if value is not None:
                try:
                    return max(1, min(6, int(value)))
                except Exception:
                    continue
        return 1

    def _infer_current_brightness(self, device: dict[str, Any]) -> int:
        traits = device.get("traits") or {}
        for key in ("brightness", "last_recorded_brightness"):
            value = traits.get(key)
            if value is not None:
                try:
                    return max(1, min(100, int(value)))
                except Exception:
                    continue
        return 50

    def _unique_devices(self, devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        unique: list[dict[str, Any]] = []
        for device in devices:
            device_id = str(device.get("id", ""))
            if device_id and device_id not in seen:
                seen.add(device_id)
                unique.append(device)
        return unique
