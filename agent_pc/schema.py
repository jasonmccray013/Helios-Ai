"""Structured browser-action schema for the Helios agent computer.

Every planner output passes through :func:`validate_action` before anything
touches a browser. Unknown actions, unknown fields, wrong types, oversized
strings and non-http(s) URLs are rejected outright -- the planner (and, by
extension, any prompt-injected page content steering it) can only ever
express the small action vocabulary defined here.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

# Action name -> {field name: (type, required, max_len_or_None)}
# ``bool`` must be checked before ``int`` (bool is an int subclass).
_ACTION_FIELDS: dict[str, dict[str, tuple[type, bool, int | None]]] = {
    "navigate": {"url": (str, True, 2048), "purpose": (str, False, 32)},
    "click": {"selector": (str, True, 512), "purpose": (str, False, 32)},
    "type": {
        "selector": (str, True, 512),
        "text": (str, True, 4000),
        "submit_after": (bool, False, None),
        "purpose": (str, False, 32),
    },
    "scroll": {
        "direction": (str, False, 8),
        "amount_px": (int, False, None),
        "selector": (str, False, 512),
    },
    "screenshot": {"name": (str, False, 64)},
    "extract": {
        "mode": (str, False, 16),
        "selector": (str, False, 512),
        "max_chars": (int, False, None),
    },
    "wait": {"seconds": (int, False, None), "selector": (str, False, 512)},
    "download": {
        "selector": (str, True, 512),
        "filename": (str, False, 128),
        "purpose": (str, False, 32),
    },
    "done": {"summary": (str, True, 2000)},
    "fail": {"reason": (str, True, 2000)},
}

PURPOSES = frozenset({"normal", "submit", "send", "purchase", "delete", "account"})
#: Purposes that always require human approval before execution.
GATED_PURPOSES = frozenset({"submit", "send", "purchase", "delete", "account"})

_SCROLL_DIRECTIONS = frozenset({"up", "down", "left", "right"})
_EXTRACT_MODES = frozenset({"text", "links", "both"})
_ALLOWED_SCHEMES = frozenset({"http", "https"})


class ActionValidationError(ValueError):
    """Planner output did not conform to the action schema."""


@dataclass(frozen=True)
class Action:
    name: str
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def purpose(self) -> str:
        return str(self.params.get("purpose", "normal"))

    def to_dict(self) -> dict[str, Any]:
        return {"action": self.name, **self.params}


def validate_url(url: str, *, allow_private_hosts: bool = False) -> str:
    """Return ``url`` if it is a navigable http(s) URL, else raise.

    Rejects non-http(s) schemes (``javascript:``, ``file:``, ``data:`` ...),
    embedded credentials, and -- unless explicitly allowed -- loopback /
    private / link-local IP literals and ``localhost`` (SSRF guard for the
    agent computer; DNS-name rebinding is the policy store's problem,
    workstream 2).
    """
    if not isinstance(url, str) or not url.strip():
        raise ActionValidationError("url must be a non-empty string")
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in _ALLOWED_SCHEMES:
        raise ActionValidationError(f"URL scheme not allowed: {parsed.scheme!r}")
    if not parsed.hostname:
        raise ActionValidationError("URL has no host")
    if parsed.username or parsed.password:
        raise ActionValidationError("URLs with embedded credentials are not allowed")
    host = parsed.hostname.lower()
    if not allow_private_hosts:
        if host == "localhost" or host.endswith(".localhost"):
            raise ActionValidationError("localhost navigation is not allowed")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None and (
            ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified
        ):
            raise ActionValidationError(f"private/reserved IP host not allowed: {host}")
    return url.strip()


def _check_type(action: str, fname: str, value: Any, ftype: type, max_len: int | None) -> None:
    if ftype is bool:
        if not isinstance(value, bool):
            raise ActionValidationError(f"{action}.{fname} must be a boolean")
        return
    if ftype is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ActionValidationError(f"{action}.{fname} must be an integer")
        return
    if not isinstance(value, ftype):
        raise ActionValidationError(f"{action}.{fname} must be a {ftype.__name__}")
    if max_len is not None and len(value) > max_len:
        raise ActionValidationError(f"{action}.{fname} exceeds {max_len} characters")


def validate_action(raw: Any, *, allow_private_hosts: bool = False) -> Action:
    """Validate raw planner output (dict or Action) into an :class:`Action`."""
    if isinstance(raw, Action):
        raw = raw.to_dict()
    if not isinstance(raw, dict):
        raise ActionValidationError(f"action must be a JSON object, got {type(raw).__name__}")
    name = raw.get("action")
    if not isinstance(name, str) or name not in _ACTION_FIELDS:
        raise ActionValidationError(f"unknown action: {name!r}")
    spec = _ACTION_FIELDS[name]
    params = {k: v for k, v in raw.items() if k != "action"}
    unknown = set(params) - set(spec)
    if unknown:
        raise ActionValidationError(f"{name}: unknown field(s): {sorted(unknown)}")
    for fname, (ftype, required, max_len) in spec.items():
        if fname not in params:
            if required:
                raise ActionValidationError(f"{name}: missing required field {fname!r}")
            continue
        _check_type(name, fname, params[fname], ftype, max_len)

    if "purpose" in params and params["purpose"] not in PURPOSES:
        raise ActionValidationError(f"{name}: purpose must be one of {sorted(PURPOSES)}")
    if name == "navigate":
        params["url"] = validate_url(params["url"], allow_private_hosts=allow_private_hosts)
    if name == "scroll":
        if params.get("direction", "down") not in _SCROLL_DIRECTIONS:
            raise ActionValidationError("scroll.direction must be up/down/left/right")
        amount = params.get("amount_px", 600)
        if not 1 <= amount <= 10000:
            raise ActionValidationError("scroll.amount_px must be 1..10000")
    if name == "extract":
        if params.get("mode", "both") not in _EXTRACT_MODES:
            raise ActionValidationError("extract.mode must be text/links/both")
        max_chars = params.get("max_chars", 8000)
        if not 100 <= max_chars <= 50000:
            raise ActionValidationError("extract.max_chars must be 100..50000")
    if name == "wait":
        seconds = params.get("seconds", 0)
        if not 0 <= seconds <= 30:
            raise ActionValidationError("wait.seconds must be 0..30")
        if not seconds and not params.get("selector"):
            raise ActionValidationError("wait needs seconds and/or selector")
    if name in ("click", "type", "download") and not params["selector"].strip():
        raise ActionValidationError(f"{name}.selector must be non-empty")
    return Action(name=name, params=params)


def schema_description() -> str:
    """Human/model-readable action vocabulary, embedded in the planner prompt."""
    lines = []
    for name, spec in _ACTION_FIELDS.items():
        fields = ", ".join(
            f"{f}{'' if req else '?'}:{t.__name__}" for f, (t, req, _m) in spec.items()
        )
        lines.append(f'- {{"action": "{name}", {fields}}}')
    return "\n".join(lines)
