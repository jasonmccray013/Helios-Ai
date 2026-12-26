import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from helios_ai_connect.gateway.command_router import CommandRouter
from helios_ai_connect.gateway.capability_manager import CapabilityManager
from helios_ai_connect.gateway.device_manager import DeviceManager
from helios_ai_connect.gateway.models import DeviceRecord
from helios_ai_connect.gateway.pairing import PairingManager
from helios_ai_connect.gateway.protocol import ProtocolTypes, build_message, validate_message
from helios_ai_connect.gateway.server import HeliosAiGateway, HeliosAiGatewayConfig
from helios_ai_connect.gateway.websocket import ConnectionHub


def test_public_dict_never_leaks_secret_material(tmp_path: Path):
    manager = DeviceManager(tmp_path / "devices.json")
    record, _secret = manager.create_from_pairing(name="Phone", platform="android")
    public = record.to_dict()
    assert "secret_hash" not in public
    assert "identity_fingerprint" not in public
    assert all("secret_hash" not in d for d in manager.list_devices())
    # ...but the registry on disk still round-trips authentication.
    loaded = DeviceManager(tmp_path / "devices.json")
    assert loaded.get(record.device_id).secret_hash == record.secret_hash


def test_corrupt_registry_is_quarantined_not_wiped(tmp_path: Path):
    registry = tmp_path / "devices.json"
    registry.write_text("{not json", encoding="utf-8")
    manager = DeviceManager(registry)
    assert manager.list_devices() == []
    quarantined = list(tmp_path.glob("devices.json.corrupt-*"))
    assert len(quarantined) == 1
    assert quarantined[0].read_text(encoding="utf-8") == "{not json"
    manager.create_from_pairing(name="Phone", platform="android")
    assert json.loads(registry.read_text(encoding="utf-8"))["devices"]


def test_load_resets_stale_online_state(tmp_path: Path):
    registry = tmp_path / "devices.json"
    manager = DeviceManager(registry)
    record, secret = manager.create_from_pairing(name="Phone", platform="android")
    manager.authenticate(record.device_id, secret, connection_id="abc")
    loaded = DeviceManager(registry)
    fetched = loaded.get(record.device_id)
    assert fetched.online is False
    assert fetched.connection_id == ""


def test_pairing_offer_consumed_once_and_code_attempts_limited():
    pairing = PairingManager(ttl_seconds=120)
    offer = pairing.create_offer("127.0.0.1", 8765)
    assert pairing.consume(offer) is True
    assert pairing.consume(offer) is False
    assert pairing.get_offer(offer.pairing_token) is None

    pairing2 = PairingManager(ttl_seconds=120)
    offer2 = pairing2.create_offer("127.0.0.1", 8765)
    wrong = "000000" if offer2.pairing_code != "000000" else "111111"
    for _ in range(pairing2.max_code_attempts):
        assert pairing2.get_offer_by_code(wrong) is None
    # Outstanding offer killed after too many guesses.
    assert pairing2.get_offer_by_code(offer2.pairing_code) is None


def test_validate_message_rejects_bad_types():
    assert validate_message(build_message("hello", {})) == (True, "")
    bad = build_message("hello", {})
    bad["payload"] = "nope"
    assert validate_message(bad)[0] is False
    bad2 = build_message("hello", {})
    bad2["type"] = 123
    assert validate_message(bad2)[0] is False
    assert validate_message("nope")[0] is False


class FakeSocket:
    def __init__(self, fail=False):
        self.closed = False
        self.sent = []
        self.fail = fail

    async def send_json(self, message):
        if self.fail:
            raise RuntimeError("boom")
        self.sent.append(message)

    async def close(self, code=1000, reason=""):
        self.closed = True


def test_reconnect_race_old_socket_cannot_evict_new():
    async def run():
        hub = ConnectionHub()
        old, new = FakeSocket(), FakeSocket()
        await hub.register(old, "dev1")
        future = await hub.set_pending("dev1", "r1")
        await hub.register(new, "dev1")
        assert old.closed is True
        with pytest.raises(RuntimeError):
            await future
        # Stale disconnect is a no-op for the live connection.
        assert await hub.unregister(old) == ""
        assert await hub.device_id_for(new) == "dev1"
        assert await hub.unregister(new) == "dev1"

    asyncio.run(run())


def test_router_send_failure_is_device_offline(tmp_path: Path):
    async def run():
        manager = DeviceManager(tmp_path / "devices.json")
        record = DeviceRecord(device_id="android_1", name="Phone", platform="android", online=True,
                              expires_at="2999-01-01T00:00:00+00:00")
        manager._devices[record.device_id] = record
        manager.save()
        hub = ConnectionHub()
        await hub.register(FakeSocket(fail=True), record.device_id)
        router = CommandRouter(manager, hub, CapabilityManager())
        result = await router.route("Phone", "launch_app", {}, timeout=1)
        assert result["success"] is False
        assert result["error_code"] == "DEVICE_OFFLINE"
        state = await hub.get(record.device_id)
        assert state.pending == {}

    asyncio.run(run())


def make_gateway(tmp_path: Path) -> HeliosAiGateway:
    config = HeliosAiGatewayConfig(
        host="127.0.0.1", port=8765, advertise=False,
        registry_path=tmp_path / "devices.json",
    )
    return HeliosAiGateway(tmp_path, config)


def test_admin_routes_fail_closed_without_token(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("HELIOS_GATEWAY_ADMIN_TOKEN", raising=False)
    gateway = make_gateway(tmp_path)
    with TestClient(gateway.app) as client:
        assert client.get("/gateway/devices").status_code == 503
        assert client.get("/gateway/pair").status_code == 503
        assert client.get("/health").status_code == 200


def test_admin_routes_require_token(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HELIOS_GATEWAY_ADMIN_TOKEN", "test-admin-token")
    gateway = make_gateway(tmp_path)
    with TestClient(gateway.app) as client:
        assert client.get("/gateway/devices").status_code == 401
        ok = client.get("/gateway/devices", headers={"X-Admin-Token": "test-admin-token"})
        assert ok.status_code == 200
        offer = client.get("/gateway/pair", headers={"Authorization": "Bearer test-admin-token"})
        assert offer.status_code == 200
        assert offer.json()["pairing_code"]
        # Pairing code must not be in the logs.
        logs = client.get("/gateway/logs", headers={"X-Admin-Token": "test-admin-token"}).json()
        assert offer.json()["pairing_code"] not in json.dumps(logs)


def test_unauthenticated_hello_does_not_hijack_or_auto_pair(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HELIOS_GATEWAY_ADMIN_TOKEN", "test-admin-token")
    gateway = make_gateway(tmp_path)
    record, _secret = gateway.device_manager.create_from_pairing(name="Phone", platform="android")
    with TestClient(gateway.app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_json(build_message(ProtocolTypes.HELLO, {"platform": "android", "device_name": "Attacker"}))
            reply = ws.receive_json()
            assert reply["type"] == ProtocolTypes.ERROR
            assert reply["payload"]["pending_id"]
            # Unauthenticated RESULT must not resolve anything / must be rejected.
            ws.send_json(build_message(ProtocolTypes.RESULT, {"device_id": record.device_id, "success": True}))
            reply2 = ws.receive_json()
            assert reply2["payload"]["error"] == "Authentication required."
            # Invalid JSON does not kill the handler.
            ws.send_text("{broken")
            assert ws.receive_json()["payload"]["error"] == "Invalid JSON."
        devices = gateway.device_manager.list_devices()
        assert len(devices) == 1
        assert devices[0]["name"] == "Phone"


def test_pairing_flow_and_reuse_rejected(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HELIOS_GATEWAY_ADMIN_TOKEN", "test-admin-token")
    gateway = make_gateway(tmp_path)
    offer = gateway.create_pairing_offer()
    with TestClient(gateway.app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_json(build_message(ProtocolTypes.PAIR_REQUEST, {
                "pairing_code": offer["pairing_code"], "device_name": "Phone", "platform": "android",
            }))
            reply = ws.receive_json()
            assert reply["type"] == ProtocolTypes.PAIR_APPROVED
            assert "secret_hash" not in json.dumps(reply)
            device_id = reply["payload"]["device"]["device_id"]
            secret = reply["payload"]["device_secret"]
        # Same code cannot pair a second device.
        with client.websocket_connect("/ws") as ws:
            ws.send_json(build_message(ProtocolTypes.PAIR_REQUEST, {
                "pairing_code": offer["pairing_code"], "device_name": "Second", "platform": "android",
            }))
            assert ws.receive_json()["type"] == ProtocolTypes.ERROR
        # Legitimate reconnect with device_id + secret still works.
        with client.websocket_connect("/ws") as ws:
            ws.send_json(build_message(ProtocolTypes.HELLO, {"device_id": device_id, "device_secret": secret}))
            assert ws.receive_json()["type"] == ProtocolTypes.DEVICE_ONLINE
            ws.receive_json()  # capabilities
            ws.send_json(build_message(ProtocolTypes.DEVICE_OFFLINE, {}))
    assert len(gateway.device_manager.list_devices()) == 1
