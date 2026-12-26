"""Receive-side store for phone -> desktop sync (SMS, location, screened calls).

The Android companion only sends these after the user explicitly opts in
per feature and grants the matching Android permission. This module is the
desktop half: strict payload validation, bounded in-memory buffers, and
nothing persisted to disk. SMS bodies and caller numbers live only in
these buffers (admin-token routes in server.py expose them) and are lost
on restart by design -- the gateway log records metadata only, never
message bodies.
"""
from __future__ import annotations

import math
from typing import Any

from .protocol import ProtocolTypes, now_iso

MAX_SMS_SENDER_CHARS = 64
MAX_SMS_BODY_CHARS = 10_000
MAX_CALL_NUMBER_CHARS = 32
MAX_BUFFERED = 100
CALL_ACTIONS = {"allowed", "blocked"}


def _clean_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > limit:
        return None
    return value


def _clean_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def validate_sync_payload(message_type: str, payload: Any) -> tuple[dict[str, Any] | None, str]:
    """Return (cleaned_record_fields, "") or (None, error). Never raises."""
    if not isinstance(payload, dict):
        return None, "Sync payload must be a JSON object."

    if message_type == ProtocolTypes.SMS_RECEIVED:
        sender = _clean_text(payload.get("sender"), MAX_SMS_SENDER_CHARS)
        body = payload.get("body")
        if sender is None:
            return None, "sms_received requires a non-empty sender."
        if not isinstance(body, str) or not body or len(body) > MAX_SMS_BODY_CHARS:
            return None, "sms_received requires a non-empty body within size limits."
        received_at = _clean_number(payload.get("received_at_ms"))
        return {
            "sender": sender,
            "body": body,
            "received_at_ms": int(received_at) if received_at is not None else None,
        }, ""

    if message_type == ProtocolTypes.LOCATION_UPDATE:
        latitude = _clean_number(payload.get("latitude"))
        longitude = _clean_number(payload.get("longitude"))
        if latitude is None or not -90.0 <= latitude <= 90.0:
            return None, "location_update requires latitude in [-90, 90]."
        if longitude is None or not -180.0 <= longitude <= 180.0:
            return None, "location_update requires longitude in [-180, 180]."
        accuracy = _clean_number(payload.get("accuracy_m"))
        if accuracy is not None and accuracy < 0:
            return None, "location_update accuracy_m must not be negative."
        provider = payload.get("provider")
        captured_at = _clean_number(payload.get("captured_at_ms"))
        return {
            "latitude": latitude,
            "longitude": longitude,
            "accuracy_m": accuracy,
            "provider": provider.strip()[:32] if isinstance(provider, str) else "",
            "captured_at_ms": int(captured_at) if captured_at is not None else None,
        }, ""

    if message_type == ProtocolTypes.CALL_SCREENED:
        number = _clean_text(payload.get("number"), MAX_CALL_NUMBER_CHARS)
        action = payload.get("action")
        if number is None:
            return None, "call_screened requires a non-empty number."
        if action not in CALL_ACTIONS:
            return None, "call_screened action must be 'allowed' or 'blocked'."
        screened_at = _clean_number(payload.get("screened_at_ms"))
        return {
            "number": number,
            "action": action,
            "screened_at_ms": int(screened_at) if screened_at is not None else None,
        }, ""

    return None, f"Unsupported sync message type: {message_type}."


class SyncStore:
    """Bounded in-memory buffers, one list per sync kind, newest last."""

    def __init__(self, max_buffered: int = MAX_BUFFERED):
        self._max = max(1, int(max_buffered))
        self._sms: list[dict[str, Any]] = []
        self._calls: list[dict[str, Any]] = []
        self._locations: dict[str, dict[str, Any]] = {}
        # (device_id, request_id) already stored. The phone re-sends an
        # item whose SYNC_ACK was lost; dedupe here so that never becomes
        # a duplicate SMS/call record. The server still acks duplicates.
        self._seen: list[tuple[str, str]] = []

    def record(
        self,
        message_type: str,
        device_id: str,
        fields: dict[str, Any],
        request_id: str = "",
    ) -> dict[str, Any] | None:
        if request_id:
            key = (device_id, request_id)
            if key in self._seen:
                return None
            self._seen = (self._seen + [key])[-1000:]
        entry = {"device_id": device_id, "received_at": now_iso(), **fields}
        if message_type == ProtocolTypes.SMS_RECEIVED:
            self._sms = (self._sms + [entry])[-self._max:]
        elif message_type == ProtocolTypes.CALL_SCREENED:
            self._calls = (self._calls + [entry])[-self._max:]
        elif message_type == ProtocolTypes.LOCATION_UPDATE:
            # Only the latest fix per device is kept; no location history.
            self._locations[device_id] = entry
        return entry

    def sms(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._sms]

    def calls(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._calls]

    def locations(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._locations.values()]
