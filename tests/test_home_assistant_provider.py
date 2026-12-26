"""Home Assistant provider tests. No network: a fake session stands in
for a real HA instance, so these prove request/response handling, not
live compatibility (that needs Jace's actual HA server)."""
from unittest.mock import Mock

import pytest
import requests

from smart_home.providers.home_assistant import (
    HomeAssistantError,
    HomeAssistantProvider,
    normalize_base_url,
)
from smart_home.service import SmartHomeService

TOKEN = "test-token-not-a-real-secret"
CREDS = {"base_url": "http://ha.local:8123", "token": TOKEN, "verify_ssl": ""}


class FakeResponse:
    def __init__(self, status_code=200, payload=None, json_error=False):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


class FakeSession:
    """Routes (method, path) -> FakeResponse or exception; records calls."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, method, url, headers=None, json=None, timeout=None, verify=None):
        path = url.split("8123", 1)[-1] if "8123" in url else url
        self.calls.append(
            {"method": method, "url": url, "path": path, "headers": headers,
             "json": json, "timeout": timeout, "verify": verify}
        )
        handler = self.routes.get((method, path))
        if handler is None:
            return FakeResponse(404, {"message": "not found"})
        if isinstance(handler, Exception):
            raise handler
        if callable(handler):
            return handler(json)
        return handler

    def service_calls(self):
        return [c for c in self.calls if "/api/services/" in c["path"]]


def provider(routes, environ=None):
    session = FakeSession(routes)
    return HomeAssistantProvider(session=session, environ=environ or {}), session


def ok_routes(extra=None):
    routes = {
        ("GET", "/api/"): FakeResponse(200, {"message": "API running."}),
        ("GET", "/api/config"): FakeResponse(
            200, {"location_name": "Home", "version": "2026.1.0"}
        ),
    }
    routes.update(extra or {})
    return routes


LIGHT_ON = {
    "entity_id": "light.kitchen",
    "state": "on",
    "attributes": {"friendly_name": "Kitchen Light", "brightness": 128,
                   "supported_color_modes": ["brightness"]},
}
CLIMATE = {
    "entity_id": "climate.living_room",
    "state": "heat",
    "attributes": {"friendly_name": "Living Room Thermostat", "temperature": 21,
                   "current_temperature": 19.5, "min_temp": 7, "max_temp": 35,
                   "hvac_modes": ["off", "heat", "cool", "auto"]},
}


# -- configuration ---------------------------------------------------------

def test_auth_fields_token_is_secret():
    fields = {f.key: f for f in HomeAssistantProvider(environ={}).auth_fields()}
    assert fields["token"].secret
    assert set(fields) == {"base_url", "token", "verify_ssl"}


@pytest.mark.parametrize("raw,expected", [
    ("http://homeassistant.local:8123", "http://homeassistant.local:8123"),
    ("http://homeassistant.local:8123/", "http://homeassistant.local:8123"),
    ("https://ha.example.com/api", "https://ha.example.com"),
    ("https://ha.example.com/api/", "https://ha.example.com"),
])
def test_normalize_base_url(raw, expected):
    assert normalize_base_url(raw) == expected


@pytest.mark.parametrize("raw", [
    "", "homeassistant.local:8123", "ftp://ha.local",
    "http://user:pass@ha.local:8123", "http://ha.local:8123/?x=1",
])
def test_normalize_base_url_rejects(raw):
    with pytest.raises(ValueError):
        normalize_base_url(raw)


def test_missing_token_and_url_are_explicit():
    p, _ = provider(ok_routes())
    with pytest.raises(ValueError, match="URL is required"):
        p.authenticate({"base_url": "", "token": TOKEN})
    with pytest.raises(ValueError, match="long-lived access token is required"):
        p.authenticate({"base_url": "http://ha.local:8123", "token": ""})


def test_env_token_used_but_not_persisted():
    p, session = provider(ok_routes(), environ={
        "HELIOS_HOME_ASSISTANT_URL": "http://ha.local:8123",
        "HELIOS_HOME_ASSISTANT_TOKEN": TOKEN,
    })
    auth = p.authenticate({"base_url": "", "token": "", "verify_ssl": ""})
    assert auth["credentials"] == {"base_url": "", "token": "", "verify_ssl": ""}
    assert session.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert auth["account_label"] == "Home Assistant (Home)"


def test_typed_credentials_win_over_env_and_are_stored():
    p, session = provider(ok_routes(), environ={
        "HELIOS_HOME_ASSISTANT_URL": "http://other.local:8123",
        "HELIOS_HOME_ASSISTANT_TOKEN": "env-token",
    })
    auth = p.authenticate(CREDS)
    assert auth["credentials"]["token"] == TOKEN
    assert auth["credentials"]["base_url"] == "http://ha.local:8123"
    assert session.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"


def test_verify_ssl_defaults_true_and_can_be_disabled():
    p, session = provider(ok_routes())
    p.authenticate(CREDS)
    assert session.calls[0]["verify"] is True
    p2, session2 = provider(ok_routes())
    p2.authenticate({**CREDS, "verify_ssl": "false"})
    assert session2.calls[0]["verify"] is False
    with pytest.raises(ValueError, match="must be true or false"):
        p2.authenticate({**CREDS, "verify_ssl": "maybe"})


# -- authentication errors ---------------------------------------------------

def test_bad_token_error_is_explicit_and_leaks_no_token():
    p, _ = provider({("GET", "/api/"): FakeResponse(401, {"message": "unauthorized"})})
    with pytest.raises(HomeAssistantError, match="rejected the access token") as exc:
        p.authenticate(CREDS)
    assert TOKEN not in str(exc.value)


def test_unreachable_ha_error_names_url():
    p, _ = provider({("GET", "/api/"): requests.exceptions.ConnectionError("refused")})
    with pytest.raises(HomeAssistantError, match="Could not reach Home Assistant"):
        p.authenticate(CREDS)


def test_non_ha_response_is_rejected():
    p, _ = provider({("GET", "/api/"): FakeResponse(200, {"hello": "world"})})
    with pytest.raises(HomeAssistantError, match="not like Home Assistant"):
        p.authenticate(CREDS)


# -- discovery ---------------------------------------------------------------

STATES = [
    LIGHT_ON,
    CLIMATE,
    {"entity_id": "switch.porch", "state": "off",
     "attributes": {"friendly_name": "Porch Switch"}},
    {"entity_id": "fan.bedroom", "state": "on",
     "attributes": {"friendly_name": "Bedroom Fan", "percentage": 50,
                    "preset_modes": ["auto", "sleep"]}},
    {"entity_id": "input_boolean.guest_mode", "state": "on", "attributes": {}},
    {"entity_id": "light.broken", "state": "unavailable",
     "attributes": {"friendly_name": "Broken Light"}},
    # Unsupported domains must not appear:
    {"entity_id": "lock.front_door", "state": "locked", "attributes": {}},
    {"entity_id": "sensor.temperature", "state": "21", "attributes": {}},
    {"entity_id": "scene.movie", "state": "scening", "attributes": {}},
    {"entity_id": "automation.morning", "state": "on", "attributes": {}},
]


def test_discovery_filters_maps_and_uses_areas():
    routes = ok_routes({
        ("GET", "/api/states"): FakeResponse(200, STATES),
        ("POST", "/api/template"): FakeResponse(
            200, {"light.kitchen": "Kitchen", "climate.living_room": "Living Room"}
        ),
    })
    p, _ = provider(routes)
    devices = p.discover_devices(CREDS)
    by_id = {d["external_id"]: d for d in devices}
    assert set(by_id) == {
        "light.kitchen", "climate.living_room", "switch.porch", "fan.bedroom",
        "input_boolean.guest_mode", "light.broken",
    }
    kitchen = by_id["light.kitchen"]
    assert kitchen["room"] == "Kitchen"
    assert kitchen["device_type"] == "light" and kitchen["is_on"]
    assert kitchen["traits"]["brightness"] == 50  # 128/255
    climate = by_id["climate.living_room"]
    assert climate["device_type"] == "ac" and climate["is_on"]
    assert climate["traits"]["temperature"] == 21
    assert by_id["switch.porch"]["device_type"] == "plug"
    assert not by_id["switch.porch"]["is_on"]
    assert by_id["fan.bedroom"]["traits"]["speed"] == 3  # 50% of 1-6
    assert by_id["light.broken"]["traits"]["available"] is False
    assert by_id["input_boolean.guest_mode"]["name"] == "Guest Mode"


def test_discovery_survives_area_template_failure():
    routes = ok_routes({
        ("GET", "/api/states"): FakeResponse(200, [LIGHT_ON]),
        ("POST", "/api/template"): FakeResponse(400, {"message": "bad template"}),
    })
    p, _ = provider(routes)
    devices = p.discover_devices(CREDS)
    assert devices[0]["room"] == "Home"


def test_discovery_rejects_non_list_states():
    p, _ = provider(ok_routes({("GET", "/api/states"): FakeResponse(200, {"x": 1})}))
    with pytest.raises(HomeAssistantError, match="did not return a list"):
        p.discover_devices(CREDS)


# -- control -----------------------------------------------------------------

def device_for(entity, traits_extra=None):
    from smart_home.providers.home_assistant import entity_to_record
    record = entity_to_record(entity)
    record["provider_credentials"] = CREDS
    if traits_extra:
        record["traits"].update(traits_extra)
    return record


def test_power_off_calls_service_and_reports_refreshed_state():
    off = {**LIGHT_ON, "state": "off", "attributes": {"friendly_name": "Kitchen Light"}}
    p, session = provider(ok_routes({
        ("POST", "/api/services/light/turn_off"): FakeResponse(200, [off]),
        ("GET", "/api/states/light.kitchen"): FakeResponse(200, off),
    }))
    result = p.execute(device_for(LIGHT_ON), "power", {"is_on": False})
    assert result["is_on"] is False
    assert result["detail"] == "Kitchen Light turned off."
    call = session.service_calls()[0]
    assert call["json"] == {"entity_id": "light.kitchen"}


def test_power_mismatch_is_not_claimed_as_success():
    # Service call accepted but HA still reports on (e.g. device lag/fault).
    p, _ = provider(ok_routes({
        ("POST", "/api/services/light/turn_off"): FakeResponse(200, []),
        ("GET", "/api/states/light.kitchen"): FakeResponse(200, LIGHT_ON),
    }))
    result = p.execute(device_for(LIGHT_ON), "power", {"is_on": False})
    assert result["is_on"] is True
    assert "still reports" in result["detail"]


def test_brightness_uses_brightness_pct():
    brighter = {**LIGHT_ON, "attributes": {"friendly_name": "Kitchen Light", "brightness": 204}}
    p, session = provider(ok_routes({
        ("POST", "/api/services/light/turn_on"): FakeResponse(200, [brighter]),
        ("GET", "/api/states/light.kitchen"): FakeResponse(200, brighter),
    }))
    result = p.execute(device_for(LIGHT_ON), "brightness", {"brightness": 80})
    assert session.service_calls()[0]["json"]["brightness_pct"] == 80
    assert "80%" in result["detail"]


def test_climate_set_temperature_and_mode():
    updated = {**CLIMATE, "attributes": {**CLIMATE["attributes"], "temperature": 22}}
    p, session = provider(ok_routes({
        ("POST", "/api/services/climate/set_temperature"): FakeResponse(200, [updated]),
        ("POST", "/api/services/climate/set_hvac_mode"): FakeResponse(200, [CLIMATE]),
        ("GET", "/api/states/climate.living_room"): FakeResponse(200, updated),
    }))
    result = p.execute(device_for(CLIMATE), "temperature", {"temperature": 22})
    assert session.service_calls()[0]["json"] == {
        "entity_id": "climate.living_room", "temperature": 22.0}
    assert "22" in result["detail"]
    p.execute(device_for(CLIMATE), "mode", {"mode": "Cool"})
    assert session.service_calls()[-1]["json"]["hvac_mode"] == "cool"


def test_climate_out_of_range_and_bad_mode_make_no_call():
    p, session = provider(ok_routes())
    with pytest.raises(ValueError, match="maximum temperature is 35"):
        p.execute(device_for(CLIMATE), "temperature", {"temperature": 40})
    with pytest.raises(ValueError, match="does not support HVAC mode 'dry'"):
        p.execute(device_for(CLIMATE), "mode", {"mode": "dry"})
    assert session.service_calls() == []


def test_fan_speed_maps_1_to_6_to_percentage():
    fan = {"entity_id": "fan.bedroom", "state": "on",
           "attributes": {"friendly_name": "Bedroom Fan", "percentage": 100}}
    p, session = provider(ok_routes({
        ("POST", "/api/services/fan/set_percentage"): FakeResponse(200, [fan]),
        ("GET", "/api/states/fan.bedroom"): FakeResponse(200, fan),
    }))
    p.execute(device_for(fan), "speed", {"speed": 3})
    assert session.service_calls()[0]["json"]["percentage"] == 50


@pytest.mark.parametrize("action,payload", [
    ("restart", {}), ("volume", {"volume": 10}), ("frobnicate", {}),
])
def test_unsupported_actions_raise_without_calling_ha(action, payload):
    p, session = provider(ok_routes())
    with pytest.raises(ValueError, match="not supported"):
        p.execute(device_for(LIGHT_ON), action, payload)
    assert session.calls == []


def test_brightness_on_switch_raises_without_calling_ha():
    switch = {"entity_id": "switch.porch", "state": "on",
              "attributes": {"friendly_name": "Porch Switch"}}
    p, session = provider(ok_routes())
    with pytest.raises(ValueError, match="only supported for lights"):
        p.execute(device_for(switch), "brightness", {"brightness": 50})
    assert session.calls == []


def test_service_failure_propagates_ha_message():
    p, _ = provider(ok_routes({
        ("POST", "/api/services/light/turn_on"): FakeResponse(
            500, {"message": "device exploded"}),
    }))
    with pytest.raises(HomeAssistantError, match="device exploded"):
        p.execute(device_for(LIGHT_ON), "power", {"is_on": True})


def test_get_status_reports_unavailable():
    broken = {"entity_id": "light.broken", "state": "unavailable", "attributes": {}}
    p, _ = provider(ok_routes({
        ("GET", "/api/states/light.broken"): FakeResponse(200, broken),
    }))
    status = p.get_status(device_for(broken))
    assert status["online"] is False
    assert "unavailable" in status["detail"]


def test_execute_without_credentials_is_explicit():
    p, _ = provider(ok_routes())
    device = device_for(LIGHT_ON)
    device["provider_credentials"] = {}
    with pytest.raises(ValueError, match="URL is required"):
        p.execute(device, "power", {"is_on": True})


# -- registry / service integration -------------------------------------------

def test_platform_registered_available_and_others_still_disabled():
    service = SmartHomeService(storage=Mock())
    platforms = {p.key: p for p in service.list_platforms()}
    assert platforms["home_assistant"].available
    assert not platforms["home_assistant"].coming_soon
    for key in ("hue", "lg", "daikin", "tuya", "nest", "smartthings"):
        assert not platforms[key].available and platforms[key].coming_soon
    assert platforms["atomberg"].available and platforms["kasa"].available


def test_restart_failure_is_logged_honestly_not_as_sent():
    storage = Mock()
    storage.get_device.return_value = {
        "id": "d1", "name": "Kitchen Light", "provider_key": "home_assistant",
        "provider_account_id": "a1", "external_id": "light.kitchen",
        "traits": {"entity_id": "light.kitchen"}, "is_on": True,
    }
    storage.get_provider_account.return_value = {"credentials": CREDS}
    service = SmartHomeService(storage=storage)
    # Real provider, no fake session: restart is rejected before any HTTP.
    assert service.restart_device("d1") is False
    logged = storage.log_activity.call_args[0][1]
    assert logged.startswith("Restart failed:")
    assert "not supported" in logged
