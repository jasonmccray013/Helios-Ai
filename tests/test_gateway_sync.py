import json
from pathlib import Path

from fastapi.testclient import TestClient

from helios_ai_connect.gateway.protocol import ProtocolTypes, build_message
from helios_ai_connect.gateway.server import HeliosAiGateway, HeliosAiGatewayConfig
from helios_ai_connect.gateway.sync_store import SyncStore, validate_sync_payload


def make_gateway(tmp_path: Path) -> HeliosAiGateway:
    config = HeliosAiGatewayConfig(
        host="127.0.0.1", port=8765, advertise=False,
        registry_path=tmp_path / "devices.json",
    )
    return HeliosAiGateway(tmp_path, config)


def paired_socket(client, gateway):
    offer = gateway.create_pairing_offer()
    ws = client.websocket_connect("/ws")
    ws.__enter__()
    ws.send_json(build_message(ProtocolTypes.PAIR_REQUEST, {
        "pairing_code": offer["pairing_code"],
        "device_name": "Phone", "platform": "android",
    }))
    reply = ws.receive_json()
    assert reply["type"] == ProtocolTypes.PAIR_APPROVED
    return ws, reply["payload"]["device"]["device_id"]


def test_validate_sync_payloads():
    fields, err = validate_sync_payload(
        ProtocolTypes.SMS_RECEIVED,
        {"sender": " +15551234567 ", "body": "hi", "received_at_ms": 123},
    )
    assert err == "" and fields["sender"] == "+15551234567" and fields["body"] == "hi"

    for bad in (
        {"sender": "", "body": "hi"},
        {"sender": "x", "body": ""},
        {"sender": "x", "body": "y" * 10_001},
        {"sender": 5, "body": "hi"},
        "nope",
    ):
        assert validate_sync_payload(ProtocolTypes.SMS_RECEIVED, bad)[0] is None

    fields, err = validate_sync_payload(
        ProtocolTypes.LOCATION_UPDATE,
        {"latitude": 47.6, "longitude": -117.4, "accuracy_m": 8.5, "provider": "gps"},
    )
    assert err == "" and fields["latitude"] == 47.6
    for bad in (
        {"latitude": 91, "longitude": 0},
        {"latitude": 0, "longitude": -181},
        {"latitude": float("nan"), "longitude": 0},
        {"latitude": True, "longitude": 0},
        {"latitude": 0, "longitude": 0, "accuracy_m": -1},
    ):
        assert validate_sync_payload(ProtocolTypes.LOCATION_UPDATE, bad)[0] is None

    fields, err = validate_sync_payload(
        ProtocolTypes.CALL_SCREENED, {"number": "+15551234567", "action": "blocked"}
    )
    assert err == "" and fields["action"] == "blocked"
    assert validate_sync_payload(
        ProtocolTypes.CALL_SCREENED, {"number": "+1", "action": "silenced"}
    )[0] is None
    assert validate_sync_payload("bogus", {})[0] is None


def test_sync_store_bounds_and_latest_location_only():
    store = SyncStore(max_buffered=3)
    for i in range(5):
        store.record(ProtocolTypes.SMS_RECEIVED, "dev1",
                     {"sender": "a", "body": f"m{i}", "received_at_ms": i})
    assert [m["body"] for m in store.sms()] == ["m2", "m3", "m4"]
    store.record(ProtocolTypes.LOCATION_UPDATE, "dev1",
                 {"latitude": 1.0, "longitude": 2.0, "accuracy_m": None,
                  "provider": "", "captured_at_ms": None})
    store.record(ProtocolTypes.LOCATION_UPDATE, "dev1",
                 {"latitude": 3.0, "longitude": 4.0, "accuracy_m": None,
                  "provider": "", "captured_at_ms": None})
    locations = store.locations()
    assert len(locations) == 1 and locations[0]["latitude"] == 3.0


def test_sync_requires_auth_and_acks_valid(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HELIOS_GATEWAY_ADMIN_TOKEN", "test-admin-token")
    gateway = make_gateway(tmp_path)
    seen = []
    gateway.on_sms_received = seen.append
    with TestClient(gateway.app) as client:
        # Unauthenticated sync is rejected and stores nothing.
        with client.websocket_connect("/ws") as ws:
            ws.send_json(build_message(ProtocolTypes.SMS_RECEIVED,
                                       {"sender": "a", "body": "secret body"}))
            assert ws.receive_json()["payload"]["error"] == "Authentication required."
        assert gateway.sync_store.sms() == []

        ws, device_id = paired_socket(client, gateway)
        try:
            sms = build_message(ProtocolTypes.SMS_RECEIVED, {
                "sender": "+15551234567", "body": "hello desktop",
                "received_at_ms": 1700000000000,
            })
            ws.send_json(sms)
            ack = ws.receive_json()
            assert ack["type"] == ProtocolTypes.SYNC_ACK
            assert ack["request_id"] == sms["request_id"]
            assert ack["payload"]["acked_type"] == ProtocolTypes.SMS_RECEIVED

            loc = build_message(ProtocolTypes.LOCATION_UPDATE, {
                "latitude": 47.6, "longitude": -117.4, "accuracy_m": 10,
                "provider": "gps", "captured_at_ms": 1700000000000,
            })
            ws.send_json(loc)
            assert ws.receive_json()["type"] == ProtocolTypes.SYNC_ACK

            call = build_message(ProtocolTypes.CALL_SCREENED, {
                "number": "+15557654321", "action": "blocked",
                "screened_at_ms": 1700000000000,
            })
            ws.send_json(call)
            assert ws.receive_json()["type"] == ProtocolTypes.SYNC_ACK

            # Re-send of the same request_id (lost ack): acked as a
            # duplicate, not stored twice.
            ws.send_json(sms)
            dup_ack = ws.receive_json()
            assert dup_ack["type"] == ProtocolTypes.SYNC_ACK
            assert dup_ack["payload"]["duplicate"] is True

            # Invalid payload: ERROR (no ack), nothing stored.
            bad = build_message(ProtocolTypes.LOCATION_UPDATE,
                                {"latitude": 999, "longitude": 0})
            ws.send_json(bad)
            reply = ws.receive_json()
            assert reply["type"] == ProtocolTypes.ERROR
            assert reply["request_id"] == bad["request_id"]
        finally:
            ws.__exit__(None, None, None)

        headers = {"X-Admin-Token": "test-admin-token"}
        sms_list = client.get("/gateway/sync/sms", headers=headers).json()["messages"]
        assert len(sms_list) == 1
        assert sms_list[0]["body"] == "hello desktop"
        assert sms_list[0]["device_id"] == device_id
        locations = client.get("/gateway/sync/location", headers=headers).json()["locations"]
        assert locations[0]["latitude"] == 47.6
        calls = client.get("/gateway/sync/calls", headers=headers).json()["calls"]
        assert calls[0]["action"] == "blocked"
        # Admin routes stay fail-closed without the token.
        assert client.get("/gateway/sync/sms").status_code == 401
        # SMS body / caller number never reach the gateway log.
        logs = client.get("/gateway/logs", headers=headers).json()
        assert "hello desktop" not in json.dumps(logs)
        assert "+15557654321" not in json.dumps(logs)
    assert len(seen) == 1 and seen[0]["body"] == "hello desktop"
