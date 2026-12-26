"""Real Home Assistant provider (REST API, long-lived access token).

Configuration comes from the smart-home settings UI (stored encrypted by
``SmartHomeStorage``) or from environment variables, never from code:

- ``HELIOS_HOME_ASSISTANT_URL``   e.g. ``http://homeassistant.local:8123``
- ``HELIOS_HOME_ASSISTANT_TOKEN`` long-lived token created in Home Assistant
  under Profile -> Security -> Long-lived access tokens
- ``HELIOS_HOME_ASSISTANT_VERIFY_SSL`` optional; set to ``false`` only for a
  self-signed HTTPS certificate on your own LAN

Values typed into the settings UI win over the environment. A token that
came from the environment is *not* copied into the stored credentials, so
rotating/removing the env var is enough to revoke Helios's access locally.

Transport is the official REST API (``/api/...``). There is no push channel:
state is read on discovery, on ``get_status`` and re-read after every
service call, and the reported result is what Home Assistant actually
reports afterwards -- a command is never claimed to have worked just
because it was sent. WebSocket is deliberately not used; nothing here
needs subscriptions, and REST keeps failure modes explicit and testable.

Supported entity domains: ``light``, ``switch``, ``input_boolean``,
``climate`` and ``fan``. Locks, scenes, scripts, media players etc. are
intentionally not exposed (locks are security-sensitive; scenes/scripts
have no meaningful on/off state to report honestly).
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit

import requests

from .base import ProviderField, SmartHomeProvider

ENV_URL = "HELIOS_HOME_ASSISTANT_URL"
ENV_TOKEN = "HELIOS_HOME_ASSISTANT_TOKEN"
ENV_VERIFY_SSL = "HELIOS_HOME_ASSISTANT_VERIFY_SSL"

SUPPORTED_DOMAINS = ("light", "switch", "input_boolean", "climate", "fan")

# Helios device_type values the existing device tiles understand.
_DEVICE_TYPE = {
    "light": "light",
    "switch": "plug",
    "input_boolean": "plug",
    "climate": "ac",
    "fan": "fan",
}

_ENTITY_ID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
# Attribute whitelist copied into traits (all JSON-serialisable as returned
# by the API). Anything else stays in Home Assistant.
_TRAIT_ATTRS = (
    "supported_features",
    "supported_color_modes",
    "color_mode",
    "color_temp_kelvin",
    "min_color_temp_kelvin",
    "max_color_temp_kelvin",
    "rgb_color",
    "effect",
    "effect_list",
    "hvac_modes",
    "hvac_action",
    "current_temperature",
    "target_temp_low",
    "target_temp_high",
    "min_temp",
    "max_temp",
    "fan_mode",
    "fan_modes",
    "preset_mode",
    "preset_modes",
    "percentage",
    "percentage_step",
    "oscillating",
    "direction",
    "device_class",
    "icon",
)

_REQUEST_TIMEOUT = 15
_AREA_CHUNK = 200


class HomeAssistantError(RuntimeError):
    """Home Assistant could not be reached or rejected the request."""


@dataclass(frozen=True)
class _Config:
    base_url: str
    token: str
    verify_ssl: bool
    # What may be persisted: env-sourced values are stored as "" so the
    # secret itself never lands in the credential vault.
    stored_url: str
    stored_token: str
    stored_verify_ssl: str


def _clean(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _parse_bool(value: Any, default: bool = True) -> bool:
    text = _clean(value).lower()
    if not text:
        return default
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    raise ValueError(
        "Home Assistant 'Verify SSL certificate' must be true or false "
        f"(got {value!r}). Leave it blank for true."
    )


def normalize_base_url(raw: str) -> str:
    """Validate/normalise a user-supplied Home Assistant base URL."""
    url = _clean(raw).rstrip("/")
    if url.lower().endswith("/api"):
        url = url[: -len("/api")].rstrip("/")
    if not url:
        raise ValueError(
            "Home Assistant URL is required. Enter it in the setup form "
            f"(e.g. http://homeassistant.local:8123) or set {ENV_URL}."
        )
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(
            f"Home Assistant URL {raw!r} is not valid. Use a full URL such as "
            "http://homeassistant.local:8123 or https://ha.example.com."
        )
    if parts.username or parts.password:
        raise ValueError(
            "Home Assistant URL must not contain a username/password. "
            "Authenticate with a long-lived access token instead."
        )
    if parts.query or parts.fragment:
        raise ValueError("Home Assistant URL must not contain a query string or fragment.")
    return url


class HomeAssistantClient:
    """Thin REST client. ``session`` is injectable for tests."""

    def __init__(self, config: _Config, session: Any = None):
        self._config = config
        self._session = session if session is not None else requests

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        url = f"{self._config.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._config.token}",
            "Content-Type": "application/json",
        }
        try:
            resp = self._session.request(
                method,
                url,
                headers=headers,
                json=body,
                timeout=_REQUEST_TIMEOUT,
                verify=self._config.verify_ssl,
            )
        except requests.exceptions.SSLError as exc:
            raise HomeAssistantError(
                f"TLS verification failed for {self._config.base_url}. If this is your own "
                "Home Assistant with a self-signed certificate, set 'Verify SSL certificate' "
                f"to false (or {ENV_VERIFY_SSL}=false). Details: {exc}"
            ) from exc
        except requests.exceptions.Timeout as exc:
            raise HomeAssistantError(
                f"Home Assistant at {self._config.base_url} did not respond within "
                f"{_REQUEST_TIMEOUT}s. Check it is running and reachable from this PC."
            ) from exc
        except requests.exceptions.ConnectionError as exc:
            raise HomeAssistantError(
                f"Could not reach Home Assistant at {self._config.base_url}. Check the URL, "
                f"that Home Assistant is running, and that this PC is on the same network. "
                f"Details: {exc}"
            ) from exc
        except requests.exceptions.RequestException as exc:
            raise HomeAssistantError(
                f"Home Assistant request to {path} failed: {exc}"
            ) from exc

        status = int(getattr(resp, "status_code", 0) or 0)
        if status in (401, 403):
            raise HomeAssistantError(
                "Home Assistant rejected the access token (HTTP "
                f"{status}). Create a long-lived token in Home Assistant under "
                "Profile -> Security -> Long-lived access tokens and paste it "
                f"in the setup form (or set {ENV_TOKEN})."
            )
        if status == 404:
            raise HomeAssistantError(
                f"Home Assistant returned 404 for {path}. The entity or service may "
                "not exist, or the URL may not point at a Home Assistant instance."
            )
        if status >= 400:
            detail = ""
            try:
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("message"):
                    detail = f" Home Assistant said: {str(payload['message'])[:300]}"
            except Exception:
                pass
            raise HomeAssistantError(
                f"Home Assistant returned HTTP {status} for {method} {path}.{detail}"
            )
        try:
            return resp.json()
        except Exception as exc:
            raise HomeAssistantError(
                f"Home Assistant at {self._config.base_url} returned a non-JSON response "
                f"for {path}; is this URL really a Home Assistant instance?"
            ) from exc

    def api_status(self) -> dict[str, Any]:
        data = self._request("GET", "/api/")
        if not isinstance(data, dict) or "message" not in data:
            raise HomeAssistantError(
                f"{self._config.base_url} answered /api/ but not like Home Assistant "
                f"(unexpected response: {str(data)[:200]})."
            )
        return data

    def config(self) -> dict[str, Any]:
        data = self._request("GET", "/api/config")
        return data if isinstance(data, dict) else {}

    def states(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/api/states")
        if not isinstance(data, list):
            raise HomeAssistantError("Home Assistant /api/states did not return a list of entities.")
        return [item for item in data if isinstance(item, dict)]

    def state(self, entity_id: str) -> dict[str, Any]:
        data = self._request("GET", f"/api/states/{entity_id}")
        if not isinstance(data, dict) or data.get("entity_id") != entity_id:
            raise HomeAssistantError(f"Home Assistant returned no state for {entity_id}.")
        return data

    def call_service(self, domain: str, service: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        result = self._request("POST", f"/api/services/{domain}/{service}", body=data)
        # HA returns the list of states that changed; an empty list only
        # means "nothing changed", not failure. Callers re-read state.
        return result if isinstance(result, list) else []

    def areas_for(self, entity_ids: list[str]) -> dict[str, str]:
        """Best-effort area (room) lookup via the template API.

        Areas are cosmetic for discovery, so any failure here returns {}
        and rooms fall back to "Home" instead of failing discovery.
        Entity ids are regex-validated before being embedded, so nothing
        user-controlled can break out of the template string.
        """
        safe = [eid for eid in entity_ids if _ENTITY_ID_RE.match(eid)]
        areas: dict[str, str] = {}
        for start in range(0, len(safe), _AREA_CHUNK):
            chunk = safe[start : start + _AREA_CHUNK]
            pairs = ", ".join(f"'{eid}': area_name('{eid}')" for eid in chunk)
            template = "{{ {" + pairs + "} | to_json }}"
            try:
                rendered = self._request("POST", "/api/template", body={"template": template})
            except HomeAssistantError:
                return areas
            # /api/template returns rendered text, not JSON; requests'
            # .json() in _request would have raised on plain text, so this
            # path only succeeds when HA renders valid JSON (to_json).
            if isinstance(rendered, dict):
                for eid, area in rendered.items():
                    if isinstance(area, str) and area.strip():
                        areas[str(eid)] = area.strip()
        return areas


def _is_on(domain: str, state: str) -> bool:
    if domain == "climate":
        return state not in ("off", "unavailable", "unknown", "")
    return state == "on"


def entity_to_record(entity: dict[str, Any], room: str = "Home") -> dict[str, Any] | None:
    entity_id = _clean(entity.get("entity_id"))
    if not _ENTITY_ID_RE.match(entity_id):
        return None
    domain = entity_id.split(".", 1)[0]
    if domain not in SUPPORTED_DOMAINS:
        return None
    state = _clean(entity.get("state")).lower()
    attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
    name = _clean(attrs.get("friendly_name")) or entity_id.split(".", 1)[1].replace("_", " ").title()

    traits: dict[str, Any] = {
        "entity_id": entity_id,
        "entity_domain": domain,
        "state": state,
        "available": state not in ("unavailable", "unknown"),
    }
    for key in _TRAIT_ATTRS:
        if key in attrs and attrs[key] is not None:
            traits[key] = attrs[key]
    if domain == "light":
        raw_brightness = attrs.get("brightness")
        if isinstance(raw_brightness, (int, float)):
            traits["brightness"] = max(0, min(100, round(float(raw_brightness) / 255 * 100)))
    if domain == "climate" and isinstance(attrs.get("temperature"), (int, float)):
        traits["temperature"] = attrs["temperature"]
    if domain == "fan" and isinstance(attrs.get("percentage"), (int, float)):
        # Existing fan tile renders a 1-6 speed; keep the real percentage too.
        traits["speed"] = max(1, min(6, round(float(attrs["percentage"]) / 100 * 6))) if attrs["percentage"] else 0

    return {
        "external_id": entity_id,
        "name": name,
        "manufacturer": "Home Assistant",
        "room": room or "Home",
        "device_type": _DEVICE_TYPE[domain],
        "image_key": _DEVICE_TYPE[domain],
        "is_on": _is_on(domain, state),
        "traits": traits,
    }


class HomeAssistantProvider(SmartHomeProvider):
    key = "home_assistant"
    name = "Home Assistant"
    manufacturer = "Home Assistant"
    available = True
    coming_soon = False

    def __init__(self, session: Any = None, environ: Mapping[str, str] | None = None):
        self._session = session
        self._environ = environ if environ is not None else os.environ

    # -- configuration ----------------------------------------------------
    def auth_fields(self) -> list[ProviderField]:
        return [
            ProviderField(
                "base_url",
                "Home Assistant URL",
                f"http://homeassistant.local:8123 (or set {ENV_URL})",
            ),
            ProviderField(
                "token",
                "Long-Lived Access Token",
                f"Profile -> Security in HA (or set {ENV_TOKEN})",
                secret=True,
            ),
            ProviderField(
                "verify_ssl",
                "Verify SSL Certificate",
                "true (false only for self-signed LAN certs)",
            ),
        ]

    def _resolve(self, credentials: dict[str, Any]) -> _Config:
        typed_url = _clean(credentials.get("base_url"))
        typed_token = _clean(credentials.get("token"))
        typed_verify = _clean(credentials.get("verify_ssl"))

        url = typed_url or _clean(self._environ.get(ENV_URL))
        token = typed_token or _clean(self._environ.get(ENV_TOKEN))
        verify_raw = typed_verify or _clean(self._environ.get(ENV_VERIFY_SSL))

        base_url = normalize_base_url(url)
        if not token:
            raise ValueError(
                "Home Assistant long-lived access token is required. Create one in "
                "Home Assistant under Profile -> Security -> Long-lived access tokens, "
                f"paste it in the setup form, or set {ENV_TOKEN}."
            )
        return _Config(
            base_url=base_url,
            token=token,
            verify_ssl=_parse_bool(verify_raw, default=True),
            stored_url=base_url if typed_url else "",
            stored_token=typed_token,
            stored_verify_ssl=typed_verify,
        )

    def _client(self, credentials: dict[str, Any]) -> tuple[_Config, HomeAssistantClient]:
        config = self._resolve(credentials)
        return config, HomeAssistantClient(config, session=self._session)

    # -- provider interface -------------------------------------------------
    def authenticate(self, credentials: dict[str, Any]) -> dict[str, Any]:
        config, client = self._client(credentials)
        client.api_status()  # fails fast on bad URL / bad token
        label = urlsplit(config.base_url).hostname or "Home Assistant"
        try:
            ha_config = client.config()
        except HomeAssistantError:
            ha_config = {}  # cosmetic only; /api/ already proved auth+reachability
        location = _clean(ha_config.get("location_name"))
        if location:
            label = f"Home Assistant ({location})"
        return {
            "account_label": label,
            "credentials": {
                "base_url": config.stored_url,
                "token": config.stored_token,
                "verify_ssl": config.stored_verify_ssl,
            },
        }

    def discover_devices(self, credentials: dict[str, Any]) -> list[dict[str, Any]]:
        _config, client = self._client(credentials)
        entities = client.states()
        records = []
        for entity in entities:
            record = entity_to_record(entity)
            if record is not None:
                records.append(record)
        areas = client.areas_for([str(r["external_id"]) for r in records])
        for record in records:
            area = areas.get(str(record["external_id"]))
            if area:
                record["room"] = area
        records.sort(key=lambda r: (str(r["room"]).lower(), str(r["name"]).lower()))
        return records

    def disconnect(self, credentials: dict[str, Any]) -> bool:
        # No server-side session exists to close. Local removal is handled
        # by storage; to fully revoke, delete the token in HA Profile ->
        # Security (or unset the env var if it came from there).
        return True

    def get_status(self, device: dict[str, Any]) -> dict[str, Any]:
        _config, client = self._client(dict(device.get("provider_credentials") or {}))
        entity_id = self._entity_id(device)
        entity = client.state(entity_id)
        state = _clean(entity.get("state")).lower()
        online = state not in ("unavailable", "unknown", "")
        record = entity_to_record(entity, room=_clean(device.get("room")) or "Home")
        return {
            "online": online,
            "is_on": record["is_on"] if record else None,
            "traits": record["traits"] if record else {"state": state},
            "detail": f"{device.get('name', entity_id)}: Home Assistant reports state '{state}'.",
        }

    # -- control ------------------------------------------------------------
    def _entity_id(self, device: dict[str, Any]) -> str:
        traits = device.get("traits") if isinstance(device.get("traits"), dict) else {}
        entity_id = _clean(traits.get("entity_id")) or _clean(device.get("external_id"))
        if not _ENTITY_ID_RE.match(entity_id):
            raise ValueError(
                f"Home Assistant entity id is missing or invalid for "
                f"{device.get('name', 'this device')!r}; rediscover devices to fix it."
            )
        domain = entity_id.split(".", 1)[0]
        if domain not in SUPPORTED_DOMAINS:
            raise ValueError(
                f"Home Assistant domain '{domain}' is not supported by Helios "
                f"(supported: {', '.join(SUPPORTED_DOMAINS)})."
            )
        return entity_id

    def execute(self, device: dict[str, Any], action: str, payload: dict[str, Any]) -> dict[str, Any]:
        _config, client = self._client(dict(device.get("provider_credentials") or {}))
        entity_id = self._entity_id(device)
        domain = entity_id.split(".", 1)[0]
        name = _clean(device.get("name")) or entity_id
        traits = device.get("traits") if isinstance(device.get("traits"), dict) else {}
        payload = payload or {}

        service_domain, service, data, expectation = self._plan(
            domain, entity_id, name, traits, action, payload
        )
        client.call_service(service_domain, service, data)

        # Re-read: report what HA says now, not what we hoped for.  If the
        # re-read fails the command may still have worked, so this is
        # unverified (state_reread False), not a failure.
        try:
            entity = client.state(entity_id)
        except HomeAssistantError as exc:
            return {
                "is_on": bool(device.get("is_on")),
                "traits": traits,
                "state_reread": False,
                "detail": (
                    f"{service_domain}.{service} was accepted by Home Assistant "
                    f"for {name}, but reading its state back failed, so the "
                    f"result is unconfirmed: {exc}"
                ),
            }
        record = entity_to_record(entity, room=_clean(device.get("room")) or "Home")
        if record is None:  # pragma: no cover - entity_id already validated
            raise HomeAssistantError(f"Home Assistant returned an unusable state for {entity_id}.")
        detail = expectation(record)
        return {"is_on": record["is_on"], "traits": record["traits"],
                "state_reread": True, "detail": detail}

    def _plan(self, domain, entity_id, name, traits, action, payload):
        """Return (service_domain, service, data, detail_fn) or raise.

        Raising here means no service call is made at all -- unsupported
        actions/domains never produce a fake success.
        """
        base = {"entity_id": entity_id}

        if action == "power":
            if "is_on" not in payload:
                raise ValueError("Power action requires an explicit is_on value.")
            want_on = bool(payload["is_on"])
            service = "turn_on" if want_on else "turn_off"

            def detail(record, want_on=want_on):
                if record["is_on"] == want_on:
                    return f"{name} turned {'on' if want_on else 'off'}."
                return (
                    f"{service} sent to {name}, but Home Assistant still reports "
                    f"state '{record['traits'].get('state')}'."
                )

            return domain, service, base, detail

        if action == "toggle":
            return "homeassistant", "toggle", base, (
                lambda record: f"{name} toggled; Home Assistant reports "
                f"state '{record['traits'].get('state')}'."
            )

        if action == "brightness":
            if domain != "light":
                raise ValueError(f"Brightness control is only supported for lights, not {domain} entities.")
            value = self._number(payload.get("brightness"), "brightness")
            pct = max(1, min(100, round(value)))
            data = {**base, "brightness_pct": pct}
            return "light", "turn_on", data, (
                lambda record: f"{name} brightness set to {pct}%"
                + (f" (Home Assistant reports {record['traits'].get('brightness')}%)."
                   if record["traits"].get("brightness") is not None else ".")
            )

        if action == "temperature":
            value = self._number(payload.get("temperature"), "temperature")
            if domain == "climate":
                low, high = traits.get("min_temp"), traits.get("max_temp")
                if isinstance(low, (int, float)) and value < float(low):
                    raise ValueError(f"{name} minimum temperature is {low}; {value:g} is below it.")
                if isinstance(high, (int, float)) and value > float(high):
                    raise ValueError(f"{name} maximum temperature is {high}; {value:g} is above it.")
                if not isinstance(low, (int, float)) and not (5 <= value <= 35):
                    raise ValueError(
                        f"Climate temperature {value:g} is outside the sane 5-35 range "
                        "(in Home Assistant's configured unit); refusing to send it."
                    )
                data = {**base, "temperature": value}
                return "climate", "set_temperature", data, (
                    lambda record: f"{name} target temperature set to {value:g} "
                    f"(Home Assistant reports {record['traits'].get('temperature')})."
                )
            if domain == "light":
                # Kasa-style colour temperature in Kelvin.
                if value <= 100:
                    raise ValueError(
                        "For a light, temperature means colour temperature in Kelvin "
                        f"(e.g. 2700-6500), not {value:g}."
                    )
                kelvin = max(1000, min(10000, round(value)))
                data = {**base, "color_temp_kelvin": kelvin}
                return "light", "turn_on", data, (
                    lambda record: f"{name} colour temperature set to {kelvin}K."
                )
            raise ValueError(f"Temperature control is not supported for {domain} entities.")

        if action == "mode":
            mode = _clean(payload.get("mode")).lower().replace(" ", "_").replace("-", "_")
            if not mode:
                raise ValueError("Mode action requires a mode value.")
            if domain == "climate":
                modes = [str(m).lower() for m in traits.get("hvac_modes") or []]
                if modes and mode not in modes:
                    raise ValueError(
                        f"{name} does not support HVAC mode '{mode}'. "
                        f"Supported: {', '.join(modes)}."
                    )
                data = {**base, "hvac_mode": mode}
                return "climate", "set_hvac_mode", data, (
                    lambda record: f"{name} mode set to {mode} "
                    f"(Home Assistant reports state '{record['traits'].get('state')}')."
                )
            if domain == "fan":
                presets = [str(p) for p in traits.get("preset_modes") or []]
                match = next((p for p in presets if p.lower() == mode), None)
                if presets and match is None:
                    raise ValueError(
                        f"{name} does not support preset '{mode}'. Supported: {', '.join(presets)}."
                    )
                data = {**base, "preset_mode": match or mode}
                return "fan", "set_preset_mode", data, (
                    lambda record: f"{name} preset set to {match or mode}."
                )
            if domain == "light":
                effects = [str(e) for e in traits.get("effect_list") or []]
                match = next((e for e in effects if e.lower() == mode), None)
                if not effects:
                    raise ValueError(f"{name} does not report any light effects to select.")
                if match is None:
                    raise ValueError(
                        f"{name} does not support effect '{mode}'. Supported: {', '.join(effects)}."
                    )
                data = {**base, "effect": match}
                return "light", "turn_on", data, (
                    lambda record: f"{name} effect set to {match}."
                )
            raise ValueError(f"Mode control is not supported for {domain} entities.")

        if action == "speed":
            if domain != "fan":
                raise ValueError(f"Speed control is only supported for fans, not {domain} entities.")
            if payload.get("percentage") is not None:
                pct = max(0, min(100, round(self._number(payload["percentage"], "percentage"))))
            else:
                speed = self._number(payload.get("speed"), "speed")
                # Helios fan vocabulary is speed 1-6; >6 is read as percent.
                pct = round(speed / 6 * 100) if speed <= 6 else round(speed)
                pct = max(0, min(100, pct))
            data = {**base, "percentage": pct}
            return "fan", "set_percentage", data, (
                lambda record: f"{name} fan speed set to {pct}% "
                f"(Home Assistant reports {record['traits'].get('percentage')}%)."
            )

        raise ValueError(
            f"Action '{action}' is not supported for Home Assistant {domain} entities. "
            "Supported: power, toggle, brightness (light), temperature "
            "(climate/light Kelvin), mode (climate/fan/light), speed (fan)."
        )

    @staticmethod
    def _number(value: Any, field: str) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{field} must be a number (got {value!r}).") from None
        if not math.isfinite(number):
            raise ValueError(f"{field} must be a finite number (got {value!r}).")
        return number


__all__ = [
    "ENV_TOKEN",
    "ENV_URL",
    "ENV_VERIFY_SSL",
    "HomeAssistantClient",
    "HomeAssistantError",
    "HomeAssistantProvider",
    "entity_to_record",
    "normalize_base_url",
]
