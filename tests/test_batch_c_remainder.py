"""Batch C remainder: dashboard/gateway revoke+expiry, cmd_control safe
subset, unlock_phone not-implemented, real boot progress."""

import asyncio
import json
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Gateway paired-device expiry / revocation
# ---------------------------------------------------------------------------

from helios_ai_connect.gateway.capability_manager import CapabilityManager
from helios_ai_connect.gateway.command_router import CommandRouter
from helios_ai_connect.gateway.device_manager import DeviceManager
from helios_ai_connect.gateway.protocol import ProtocolTypes, build_message
from helios_ai_connect.gateway.server import HeliosAiGateway, HeliosAiGatewayConfig
from helios_ai_connect.gateway.websocket import ConnectionHub


def test_paired_device_gets_expiry_and_public_dict_is_clean(tmp_path):
    manager = DeviceManager(tmp_path / "devices.json", device_ttl_seconds=3600)
    record, secret = manager.create_from_pairing(name="Phone", platform="android")
    assert record.expires_at
    public = record.to_dict()
    assert public["expired"] is False
    assert public["expires_at"] == record.expires_at
    assert "secret_hash" not in public
    authed, error = manager.authenticate_with_status(record.device_id, secret)
    assert error == "" and authed is record


def test_revoked_and_expired_auth_errors_are_explicit_but_not_an_oracle(tmp_path):
    manager = DeviceManager(tmp_path / "devices.json")
    record, secret = manager.create_from_pairing(name="Phone", platform="android")
    manager.revoke(record.device_id)
    assert record.revoked_at
    # Legitimate holder learns it was revoked...
    assert manager.authenticate_with_status(record.device_id, secret) == (None, "DEVICE_REVOKED")
    # ...a wrong secret learns nothing about the device's state.
    assert manager.authenticate_with_status(record.device_id, "wrong") == (None, "AUTH_FAILED")
    assert manager.authenticate_with_status("nope", secret) == (None, "AUTH_FAILED")

    record2, secret2 = manager.create_from_pairing(name="Tablet", platform="android")
    record2.expires_at = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    manager.save()
    assert manager.authenticate_with_status(record2.device_id, secret2) == (None, "DEVICE_EXPIRED")
    assert manager.authenticate_with_status(record2.device_id, "wrong") == (None, "AUTH_FAILED")
    assert record2.to_dict()["expired"] is True


def test_legacy_registry_without_expiry_is_backfilled(tmp_path):
    registry = tmp_path / "devices.json"
    recent = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    ancient = (datetime.now(timezone.utc) - timedelta(days=365)).isoformat()
    registry.write_text(json.dumps({"devices": {
        "android_recent": {"device_id": "android_recent", "name": "Recent",
                           "platform": "android", "paired_at": recent},
        "android_ancient": {"device_id": "android_ancient", "name": "Ancient",
                            "platform": "android", "paired_at": ancient},
    }}), encoding="utf-8")
    manager = DeviceManager(registry, device_ttl_seconds=90 * 24 * 3600)
    assert manager.get("android_recent").expires_at
    assert manager.get("android_recent").is_expired() is False
    # Paired long before expiry existed: bounded lifetime already passed,
    # so it must re-pair rather than keep a non-expiring secret.
    assert manager.get("android_ancient").is_expired() is True
    # Backfill persisted.
    reloaded = DeviceManager(registry)
    assert reloaded.get("android_recent").expires_at == manager.get("android_recent").expires_at


def test_router_refuses_expired_revoked_and_unlock(tmp_path):
    async def run():
        manager = DeviceManager(tmp_path / "devices.json")
        record, _secret = manager.create_from_pairing(name="Phone", platform="android")
        router = CommandRouter(manager, ConnectionHub(), CapabilityManager())

        # unlock_phone refused before any device lookup.
        result = await router.route("Phone", "unlock_phone", {"pin": "1234"})
        assert result["success"] is False
        assert result["error_code"] == "NOT_IMPLEMENTED"
        result = await router.route("NoSuchDevice", "unlock_phone", {})
        assert result["error_code"] == "NOT_IMPLEMENTED"

        record.expires_at = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        result = await router.route("Phone", "get_battery", {})
        assert result["error_code"] == "DEVICE_EXPIRED"

        record.expires_at = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        manager.revoke(record.device_id)
        result = await router.route("Phone", "get_battery", {})
        assert result["error_code"] == "DEVICE_REVOKED"

    asyncio.run(run())


def make_gateway(tmp_path):
    config = HeliosAiGatewayConfig(
        host="127.0.0.1", port=8765, advertise=False,
        registry_path=tmp_path / "devices.json",
    )
    return HeliosAiGateway(tmp_path, config)


def test_gateway_revoke_endpoint_admin_gated_and_cuts_auth(tmp_path, monkeypatch):
    gateway = make_gateway(tmp_path)
    record, secret = gateway.device_manager.create_from_pairing(name="Phone", platform="android")

    monkeypatch.delenv("HELIOS_GATEWAY_ADMIN_TOKEN", raising=False)
    with TestClient(gateway.app) as client:
        # Admin-token requirement stays fail-closed for revoke too.
        assert client.post(f"/gateway/devices/{record.device_id}/revoke").status_code == 503

    monkeypatch.setenv("HELIOS_GATEWAY_ADMIN_TOKEN", "test-admin-token")
    headers = {"X-Admin-Token": "test-admin-token"}
    with TestClient(gateway.app) as client:
        assert client.post(f"/gateway/devices/{record.device_id}/revoke").status_code == 401
        missing = client.post("/gateway/devices/nope/revoke", headers=headers)
        assert missing.status_code == 404
        assert missing.json()["error_code"] == "DEVICE_NOT_FOUND"

        ok = client.post(f"/gateway/devices/{record.device_id}/revoke", headers=headers)
        assert ok.status_code == 200
        assert ok.json()["device"]["revoked"] is True
        assert ok.json()["device"]["revoked_at"]

        # The device secret no longer authenticates, with an explicit code.
        with client.websocket_connect("/ws") as ws:
            ws.send_json(build_message(
                ProtocolTypes.HELLO,
                {"device_id": record.device_id, "device_secret": secret},
            ))
            reply = ws.receive_json()
            assert reply["type"] == ProtocolTypes.ERROR
            assert reply["payload"]["error_code"] == "DEVICE_REVOKED"


def test_gateway_socket_loses_access_when_revoked_mid_connection(tmp_path, monkeypatch):
    monkeypatch.setenv("HELIOS_GATEWAY_ADMIN_TOKEN", "test-admin-token")
    gateway = make_gateway(tmp_path)
    record, secret = gateway.device_manager.create_from_pairing(name="Phone", platform="android")
    with TestClient(gateway.app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_json(build_message(
                ProtocolTypes.HELLO,
                {"device_id": record.device_id, "device_secret": secret},
            ))
            assert ws.receive_json()["type"] == ProtocolTypes.DEVICE_ONLINE
            ws.receive_json()  # capabilities
            gateway.device_manager.revoke(record.device_id)
            ws.send_json(build_message(ProtocolTypes.EVENT, {"note": "hi"}))
            reply = ws.receive_json()
            assert reply["payload"]["error_code"] == "DEVICE_REVOKED"


# ---------------------------------------------------------------------------
# Dashboard session/device expiry + revocation
# ---------------------------------------------------------------------------

class FakeClock:
    def __init__(self, start=1_700_000_000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_dashboard(clock, session_ttl=3600, device_ttl=86400):
    from dashboard.server import DashboardServer

    return DashboardServer(
        session_ttl_seconds=session_ttl,
        device_ttl_seconds=device_ttl,
        clock=clock,
    )


def pin_login(client, server):
    key = server.new_key()
    response = client.post("/login", json={"pin": key})
    assert response.status_code == 200
    return response.json()


def qr_pair(client, server):
    key = server.new_key()
    response = client.get(f"/auto-login?key={key}")
    assert response.status_code == 200
    token = re.search(r"helios-ai_token','([^']+)'", response.text).group(1)
    device_token = re.search(r"helios-ai_device_token','([^']+)'", response.text).group(1)
    return token, device_token


def test_dashboard_session_expiry_is_enforced_with_explicit_code():
    clock = FakeClock()
    server = make_dashboard(clock, session_ttl=3600)
    with TestClient(server.app) as client:
        login = pin_login(client, server)
        assert login["expires_in"] == 3600
        headers = {"Authorization": f"Bearer {login['token']}"}
        assert client.get("/api/devices", headers=headers).status_code == 200

        clock.advance(3601)
        expired = client.get("/api/devices", headers=headers)
        assert expired.status_code == 401
        assert expired.json()["error_code"] == "TOKEN_EXPIRED"

        invalid = client.get("/api/devices", headers={"Authorization": "Bearer nope"})
        assert invalid.json()["error_code"] == "TOKEN_INVALID"
        missing = client.get("/api/devices")
        assert missing.json()["error_code"] == "AUTH_REQUIRED"


def test_dashboard_device_revoke_kills_device_and_live_sessions():
    clock = FakeClock()
    server = make_dashboard(clock)
    with TestClient(server.app) as client:
        admin = pin_login(client, server)
        admin_headers = {"Authorization": f"Bearer {admin['token']}"}
        session_token, device_token = qr_pair(client, server)

        devices = client.get("/api/devices", headers=admin_headers).json()["devices"]
        assert len(devices) == 1
        device_id = devices[0]["device_id"]
        # Listing never leaks the device token or session key.
        assert device_token not in json.dumps(devices)

        # Device login mints a fresh session while paired.
        relogin = client.post("/api/device-login", json={"device_token": device_token})
        assert relogin.status_code == 200
        assert relogin.json()["device_id"] == device_id
        assert relogin.json()["device_expires_at"] > clock.now

        revoked = client.post(f"/api/devices/{device_id}/revoke", headers=admin_headers)
        assert revoked.status_code == 200
        assert revoked.json()["revoked_sessions"] >= 2

        # Device token and both live sessions are dead, explicitly.
        again = client.post("/api/device-login", json={"device_token": device_token})
        assert again.status_code == 401
        assert again.json()["error_code"] == "DEVICE_REVOKED"
        for tok in (session_token, relogin.json()["token"]):
            dead = client.get("/api/devices", headers={"Authorization": f"Bearer {tok}"})
            assert dead.status_code == 401
            assert dead.json()["error_code"] == "TOKEN_REVOKED"

        assert client.get("/api/devices", headers=admin_headers).json()["devices"] == []
        missing = client.post(f"/api/devices/{device_id}/revoke", headers=admin_headers)
        assert missing.status_code == 404
        assert missing.json()["error_code"] == "DEVICE_NOT_FOUND"


def test_dashboard_device_expiry_and_revoke_all_and_logout():
    clock = FakeClock()
    server = make_dashboard(clock, session_ttl=100000, device_ttl=7200)
    with TestClient(server.app) as client:
        _session, device_token = qr_pair(client, server)
        clock.advance(7201)
        expired = client.post("/api/device-login", json={"device_token": device_token})
        assert expired.status_code == 401
        assert expired.json()["error_code"] == "DEVICE_TOKEN_EXPIRED"
        # The session minted from that device died with it.
        assert server.list_paired_devices() == []

        admin = pin_login(client, server)
        headers = {"Authorization": f"Bearer {admin['token']}"}
        _s2, device_token2 = qr_pair(client, server)
        result = client.post("/api/revoke-devices", headers=headers)
        assert result.json()["revoked_devices"] == 1
        assert result.json()["revoked_sessions"] >= 1
        dead = client.post("/api/device-login", json={"device_token": device_token2})
        assert dead.json()["error_code"] == "DEVICE_REVOKED"

        # Logout revokes only the caller's session.
        assert client.post("/api/logout", headers=headers).status_code == 200
        after = client.get("/api/devices", headers=headers)
        assert after.json()["error_code"] == "TOKEN_REVOKED"


def test_dashboard_websocket_revalidates_token_per_message():
    clock = FakeClock()
    server = make_dashboard(clock, session_ttl=60)
    with TestClient(server.app) as client:
        login = pin_login(client, server)
        with client.websocket_connect(f"/ws?token={login['token']}") as ws:
            clock.advance(61)
            ws.send_json({"type": "command", "text": "hello"})
            # Drain any queued history/sys messages until the error.
            for _ in range(10):
                reply = ws.receive_json()
                if reply.get("error_code"):
                    break
            assert reply["error_code"] == "TOKEN_EXPIRED"
        # And a fresh socket with the expired token is refused at connect.
        with pytest.raises(Exception):
            with client.websocket_connect(f"/ws?token={login['token']}"):
                pass


def test_dashboard_revoke_closes_live_sockets():
    clock = FakeClock()
    server = make_dashboard(clock)

    class FakeSocket:
        def __init__(self):
            self.closed = None

        async def close(self, code=1000, reason=""):
            self.closed = (code, reason)

    async def run():
        with TestClient(server.app) as client:
            token, device_token = qr_pair(client, server)
            device_id = server.list_paired_devices()[0]["device_id"]
            fake = FakeSocket()
            server._register_socket(token, fake)
            server._clients.add(fake)
            result = await server.revoke_device(device_id)
            assert result["closed_sockets"] == 1
            assert fake.closed[0] == 4001
            assert fake not in server._clients

    asyncio.run(run())


# ---------------------------------------------------------------------------
# cmd_control safe subset
# ---------------------------------------------------------------------------

from actions.cmd_control import EXCLUDED_COMMANDS, SAFE_ACTIONS, run_command


@pytest.fixture()
def home_tmp():
    path = Path(tempfile.mkdtemp(prefix="helios-cmd-test-", dir=Path.home()))
    yield path
    shutil.rmtree(path, ignore_errors=True)


def test_cmd_open_file_in_allowlisted_editor(home_tmp):
    target = home_tmp / "notes.txt"
    target.write_text("hello", encoding="utf-8")
    launched = []
    result = run_command(
        {"action": "open_file", "path": str(target), "app": "notepad"},
        launcher=lambda argv: launched.append(argv) or 4242,
    )
    # On platforms without any allowlisted editor binary this is an
    # explicit EDITOR_UNAVAILABLE, never a fake success.
    if result["success"]:
        assert result["pid"] == 4242
        assert launched and str(target) in launched[0]
    else:
        assert result["error_code"] == "EDITOR_UNAVAILABLE"


def test_cmd_open_file_refusals(home_tmp, monkeypatch):
    exe = home_tmp / "evil.exe"
    exe.write_bytes(b"MZ")
    result = run_command({"action": "open_file", "path": str(exe)})
    assert result["error_code"] == "EXECUTABLE_REFUSED"

    weird = home_tmp / "data.xyz123"
    weird.write_text("x")
    result = run_command({"action": "open_file", "path": str(weird)})
    assert result["error_code"] == "EXTENSION_NOT_ALLOWED"

    notes = home_tmp / "notes.txt"
    notes.write_text("x")
    result = run_command({"action": "open_file", "path": str(notes), "app": "calc"})
    assert result["error_code"] == "EDITOR_NOT_ALLOWED"

    monkeypatch.setattr("actions.cmd_control.shutil.which", lambda _name: None)
    result = run_command(
        {"action": "open_file", "path": str(notes), "app": "notepad"},
        launcher=lambda argv: 1,
    )
    assert result["error_code"] == "EDITOR_UNAVAILABLE"

    result = run_command({"action": "open_file", "path": str(home_tmp / "missing.txt")})
    assert result["error_code"] == "NOT_FOUND"


def test_cmd_paths_confined_and_credentials_denied(home_tmp):
    outside = "/etc/passwd" if Path("/etc/passwd").exists() else "C:\\Windows\\win.ini"
    result = run_command({"action": "open_file", "path": outside, "app": "notepad"})
    assert result["success"] is False
    assert result["error_code"] in ("PATH_OUTSIDE_ALLOWED_ROOTS", "PATH_DENIED", "NOT_FOUND")

    ssh_dir = home_tmp / ".ssh"
    ssh_dir.mkdir()
    key = ssh_dir / "id_rsa"
    key.write_text("secret")
    result = run_command({"action": "open_file", "path": str(key), "app": "notepad"})
    assert result["error_code"] == "PATH_DENIED"

    (home_tmp / ".env").write_text("TOKEN=x")
    (home_tmp / "visible.txt").write_text("ok")
    result = run_command({"action": "list_dir", "path": str(home_tmp)})
    assert result["success"] is True
    names = [e["name"] for e in result["entries"]]
    assert "visible.txt" in names
    assert ".env" not in names and ".ssh" not in names


def test_cmd_task_parsing_and_exclusions(home_tmp):
    target = home_tmp / "mech.txt"
    target.write_text("x")
    launched = []
    result = run_command(
        {"task": f"open {target} with notepad"},
        launcher=lambda argv: launched.append(argv) or 7,
    )
    assert result["action"] == "open_file"
    assert result["success"] or result["error_code"] == "EDITOR_UNAVAILABLE"

    for task in (
        "delete everything in downloads",
        "run powershell to list processes",
        "shutdown the computer",
        "install spotify",
        "kill the chrome process",
        "show me the api keys",
        "run setup.exe",
        "restart the pc as admin",
    ):
        result = run_command({"task": task})
        assert result["success"] is False, task
        assert result["error_code"] == "EXCLUDED_COMMAND", task

    result = run_command({"task": "make me a sandwich"})
    assert result["error_code"] == "UNSUPPORTED_COMMAND"

    for action in EXCLUDED_COMMANDS:
        result = run_command({"action": action})
        assert result["error_code"] == "EXCLUDED_COMMAND", action
    result = run_command({"action": "teleport"})
    assert result["error_code"] == "UNSUPPORTED_COMMAND"
    assert set(result["safe_actions"]) == set(SAFE_ACTIONS)


def test_cmd_read_only_actions(home_tmp, monkeypatch):
    info = run_command({"action": "system_info"})
    assert info["success"] is True
    assert "environ" not in json.dumps(info).lower()

    usage = run_command({"action": "disk_usage", "path": str(home_tmp)})
    assert usage["success"] is True and usage["free"] > 0

    bad = run_command({"action": "ping", "host": "bad host; rm -rf"})
    assert bad["error_code"] == "INVALID_HOST"

    def fake_runner(argv, **_kwargs):
        assert isinstance(argv, list)  # never a shell string
        return subprocess.CompletedProcess(argv, 0, stdout="1 packets transmitted, 1 received")

    ping = run_command({"action": "ping", "host": "example.com"}, runner=fake_runner)
    assert ping["success"] is True and ping["reachable"] is True

    monkeypatch.setattr(
        "actions.cmd_control.socket.gethostbyname_ex",
        lambda host: (host, [], ["93.184.216.34"]),
    )
    dns = run_command({"action": "dns_lookup", "host": "example.com"})
    assert dns["addresses"] == ["93.184.216.34"]

    for url in ("file:///etc/passwd", "https://user:pass@example.com/", "javascript:alert(1)"):
        result = run_command({"action": "open_url", "url": url}, launcher=lambda argv: 1)
        assert result["error_code"] == "INVALID_URL", url

    processes = run_command({"action": "process_list"})
    if processes["success"]:
        assert all("cmdline" not in p for p in processes["processes"])
    else:
        assert processes["error_code"] == "DEPENDENCY_MISSING"


def test_cmd_control_module_has_no_shell():
    import ast

    source = (ROOT / "actions" / "cmd_control.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            assert not any(kw.arg == "shell" for kw in node.keywords)
    assert "os.system" not in source


# ---------------------------------------------------------------------------
# unlock_phone: explicitly not implemented everywhere
# ---------------------------------------------------------------------------

def test_unlock_refused_at_every_python_layer():
    from actions.helios_ai_connect import ANDROID_ACTION_PARAMETERS, connect_execute
    from actions.unlock_device import unlock_device

    assert "unlock_phone" not in ANDROID_ACTION_PARAMETERS
    result = json.loads(unlock_device({"target": "Phone"}))
    assert result["success"] is False
    assert result["error_code"] == "NOT_IMPLEMENTED"

    result = json.loads(connect_execute(
        {"device": "Phone", "action": "unlock_phone", "parameters": {"pin": "1234"}}
    ))
    assert result["success"] is False
    assert result["error_code"] == "NOT_IMPLEMENTED"
    assert "1234" not in json.dumps(result)


def test_unlock_not_advertised_or_pin_stored_anywhere():
    android_caps = (
        ROOT / "helios-ai-connect-android/app/src/main/java/com/heliosai/connect/core/AgentStateStore.kt"
    ).read_text(encoding="utf-8")
    assert '"unlock_phone"' not in android_caps

    handler = (
        ROOT / "helios-ai-connect-android/app/src/main/java/com/heliosai/connect/commands/DeviceCommandHandler.kt"
    ).read_text(encoding="utf-8")
    assert '"unlock_phone" ->' not in handler
    assert "no unlock_phone command exists" in handler

    ui_source = (ROOT / "ui.py").read_text(encoding="utf-8")
    assert "device_pins" not in ui_source
    assert 'QPushButton("Set PIN")' not in ui_source
    assert '"Revoke"' in ui_source

    main_source = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "unlock_phone is NOT implemented" in main_source


# ---------------------------------------------------------------------------
# Boot progress
# ---------------------------------------------------------------------------

from core.boot_progress import BOOT_STEPS, BootProgress


def test_boot_percent_is_derived_from_real_transitions():
    ticks = iter([0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0])
    progress = BootProgress(BOOT_STEPS, clock=lambda: next(ticks, 10.0))
    snap = progress.snapshot()
    assert snap["percent"] == 0 and snap["complete"] is False

    progress.set_tip("warming up")
    assert progress.snapshot()["percent"] == 0  # a tip never moves progress

    progress.start("Load configuration")
    assert progress.snapshot()["percent"] == 0  # running is not done
    progress.complete("Load configuration")
    snap = progress.snapshot()
    assert snap["percent"] == round(100 / len(BOOT_STEPS))
    assert snap["current"] == "Start attention monitor"

    progress.fail("Start dashboard server", "port busy")
    for step in BOOT_STEPS:
        if step not in ("Load configuration", "Start dashboard server"):
            progress.complete(step)
    snap = progress.snapshot()
    assert snap["percent"] == 100
    assert snap["complete"] is True
    assert snap["succeeded"] is False  # 100% terminal, but one failed
    assert snap["failed"] == ["Start dashboard server"]

    with pytest.raises(ValueError):
        progress.set_status("Load configuration", "almost-done")


def test_boot_overlay_and_main_have_no_simulated_progress():
    ui_source = (ROOT / "ui.py").read_text(encoding="utf-8")
    # The old no-op methods are gone; overlay renders tracker snapshots.
    assert "def add_step(self, text: str):\n        pass" not in ui_source
    assert "BootProgress(BOOT_STEPS)" in ui_source
    assert "_maybe_finish" in ui_source

    main_source = (ROOT / "main.py").read_text(encoding="utf-8")
    # No hard-coded boot percentages anywhere in the runner.
    assert not re.search(r"boot_set_progress\(\d", main_source)
    assert "Initialize audio" not in main_source
    for step in BOOT_STEPS:
        assert step in main_source or step in ui_source
