"""actions/unlock_device.py -- remote phone unlock: NOT IMPLEMENTED.

Deliberately not implemented, and refused at every layer (here, in
actions/helios_ai_connect.connect_execute, in the gateway command
router, and in the Android companion):

Unlocking a phone remotely would require storing the lock-screen PIN on
the desktop (previously plaintext in app_settings.json) and replaying it
to the phone over the gateway's plaintext LAN WebSocket, then typing it
into the lock screen via accessibility automation. That reduces the
phone's lock screen to the strength of LAN access plus desktop file
access: anyone who can read the settings file, sniff the LAN, or reach
the gateway learns or replays the PIN. There is no way to do this
without weakening the lock screen -- Android provides no API for a
third-party app to dismiss a secure lock screen, by design -- so Helios
does not do it. Unlock the phone on the phone (biometrics/PIN), then
paired-device commands work as normal.

This stub exists so the assistant gives that precise answer instead of
improvising a workaround (e.g. UI automation to type a PIN).
"""

from __future__ import annotations

import json

UNLOCK_NOT_IMPLEMENTED = (
    "Remote phone unlock is not implemented: it would require storing "
    "and replaying the lock-screen PIN, which weakens the phone's lock "
    "screen to LAN/desktop-file access. Unlock the phone on the phone."
)


def unlock_device(parameters: dict | None = None, response=None, player=None,
                  session_memory=None) -> str:
    target = ""
    if isinstance(parameters, dict):
        target = str(parameters.get("target") or parameters.get("device_id") or "")
    if player is not None and hasattr(player, "write_log"):
        try:
            player.write_log("[unlock_device] Refused: not implemented (see README).")
        except Exception:
            pass
    return json.dumps({
        "success": False,
        "action": "unlock_phone",
        "device": target,
        "error": UNLOCK_NOT_IMPLEMENTED,
        "error_code": "NOT_IMPLEMENTED",
    }, indent=2)
