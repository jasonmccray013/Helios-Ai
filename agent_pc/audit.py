"""agent_pc/audit.py — append-only JSONL audit log with secret redaction.

Every agent-computer action lands here as one JSON object per line:
timestamp, url, action, result, screenshot ref, plus free-form detail.
Detail is redacted before it touches disk: sensitive keys, bearer
tokens, key=value secrets, sensitive URL query parameters, JWTs and
common API-key shapes never reach the file.

Append-only by construction: this module exposes record() and query()
and deliberately no update/delete/truncate. (Filesystem-level tampering
by a local user is out of scope for Phase 1; the log is evidence for
the owner, not a WORM store.)
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

REDACTED = "[REDACTED]"

_SENSITIVE_KEY = re.compile(
    r"(password|passwd|pwd|secret|token|api[_-]?key|apikey|auth|"
    r"authorization|cookie|session|credential|private[_-]?key|otp|"
    r"one[_-]?time|pin\b|card[_-]?number|cvv|cvc|ssn|seed|mnemonic)",
    re.IGNORECASE)

# key=value / key: value secrets inside free text.
_KV_SECRET = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|authorization|"
    r"cookie|sessionid|otp|cvv)\b(\s*[:=]\s*)(\S+)")
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]+")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}\b")
_API_KEY_SHAPE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|"
    r"xox[baprs]-[A-Za-z0-9\-]{10,}|AKIA[A-Z0-9]{16})\b")
# 13-19 digit runs (card-like), allowing spaces/dashes between groups.
_CARD_LIKE = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")

_SENSITIVE_QUERY = {
    "password", "passwd", "pwd", "secret", "token", "access_token",
    "refresh_token", "api_key", "apikey", "key", "auth", "authorization",
    "session", "sessionid", "otp", "code", "signature", "sig",
}


def redact_text(text: str) -> str:
    out = _BEARER.sub(f"Bearer {REDACTED}", str(text))
    out = _KV_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
    out = _JWT.sub(REDACTED, out)
    out = _API_KEY_SHAPE.sub(REDACTED, out)
    out = _CARD_LIKE.sub(REDACTED, out)
    return out


def redact_url(url: str) -> str:
    """Redact sensitive query params and any embedded password."""
    text = str(url or "")
    try:
        parsed = urlparse(text)
    except ValueError:
        return redact_text(text)
    if not parsed.scheme and not parsed.netloc:
        return redact_text(text)
    query = urlencode([
        (k, REDACTED if k.lower() in _SENSITIVE_QUERY else v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
    ])
    netloc = parsed.hostname or ""
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    if parsed.username:
        netloc = f"{parsed.username}:{REDACTED}@{netloc}"
    return urlunparse((parsed.scheme, netloc, parsed.path,
                       parsed.params, query, ""))  # fragment dropped


def redact(value: Any, _key: str = "") -> Any:
    """Deep-redact a JSON-able value. Sensitive keys lose their value
    entirely; strings are pattern-redacted; URLs get query redaction."""
    if _key and _SENSITIVE_KEY.search(_key):
        return REDACTED
    if isinstance(value, dict):
        return {str(k): redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        if "://" in value:
            return redact_url(value)
        return redact_text(value)
    return value


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class AuditLog:
    """Append-only JSONL log. Thread-safe within one process."""

    def __init__(self, path, fsync: bool = True):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fsync = fsync
        self._lock = threading.Lock()

    def record(self, action: str, result: str, url: str = "",
               screenshot_ref: str = "", detail: Any = None,
               actor: str = "agent") -> dict:
        entry = {
            "id": uuid.uuid4().hex,
            "timestamp": _utc_now_iso(),
            "actor": str(actor),
            "action": str(action),
            "result": str(result),
            "url": redact_url(url) if url else "",
            # Screenshot refs are workspace-relative names; keep only
            # the final component so a ref can never smuggle a path.
            "screenshot_ref": Path(str(screenshot_ref)).name
                              if screenshot_ref else "",
            "detail": redact(detail) if detail is not None else {},
        }
        line = json.dumps(entry, ensure_ascii=False, default=str)
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
                if self._fsync:
                    os.fsync(fh.fileno())
        return entry

    def query(self, limit: int = 100, action: Optional[str] = None,
              result: Optional[str] = None,
              url_contains: Optional[str] = None,
              since: Optional[str] = None,
              until: Optional[str] = None) -> list:
        """Filtered entries, chronological, at most the last `limit`.

        since/until are ISO timestamps compared lexicographically,
        which is correct for the UTC 'Z' format record() writes.
        Corrupt/partial lines are skipped, never fatal.
        """
        if not self.path.exists():
            return []
        out = []
        with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(entry, dict):
                    continue
                if action and entry.get("action") != action:
                    continue
                if result and entry.get("result") != result:
                    continue
                if url_contains and url_contains not in str(entry.get("url", "")):
                    continue
                ts = str(entry.get("timestamp", ""))
                if since and ts < since:
                    continue
                if until and ts > until:
                    continue
                out.append(entry)
        if limit and limit > 0:
            out = out[-int(limit):]
        return out

    def count(self) -> int:
        if not self.path.exists():
            return 0
        with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
            return sum(1 for line in fh if line.strip())
