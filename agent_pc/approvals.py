"""agent_pc/approvals.py — human approval queue for gated actions.

Read/browse run automatically. Submit / send / purchase / delete /
account-change (policy.APPROVAL_REQUIRED_ACTIONS) must clear this
queue first. Design follows core/confirm.py's lesson — the decision
comes from the interface, never from a model-supplied parameter — but
generalises its single in-memory banner into a persistent queue:

  * create/list/get/approve/deny/expire/consume API;
  * persistence to a JSON file (atomic replace), so a restart does
    not silently approve or lose pending requests — anything already
    past its deadline on load is expired (default deny);
  * timeout defaults to deny: check() on an expired request is False,
    forever. There is no path from "nobody answered" to "approved";
  * approvals are single-use: consume() moves approved -> consumed so
    one tap cannot authorise a replayed purchase/delete;
  * detail payloads are redacted (audit.redact) before persistence,
    so the queue file never holds secrets;
  * UI hook interface for HUD/dashboard: bind an object with
    notify_pending(record) / notify_resolved(record), or use
    ConfirmBannerHook to adapt core/confirm.py-style show/hide
    callbacks. Hook failures never change a decision.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Optional, Protocol

try:
    from .audit import redact, redact_url
    from .policy import requires_approval
except ImportError:  # direct-module import (tests, scripts)
    from audit import redact, redact_url  # type: ignore
    from policy import requires_approval  # type: ignore

DEFAULT_TIMEOUT_SECONDS = 300.0
PENDING = "pending"
APPROVED = "approved"
DENIED = "denied"
EXPIRED = "expired"
CONSUMED = "consumed"
AUTO_APPROVED = "auto_approved"


class ApprovalUIHook(Protocol):
    """HUD/dashboard interface. Records are plain redacted dicts."""

    def notify_pending(self, record: dict) -> None: ...
    def notify_resolved(self, record: dict) -> None: ...


class ConfirmBannerHook:
    """Adapt core/confirm.py-style show(title, detail)/hide() callbacks.

    Note: that banner shows one item at a time; the queue remains the
    source of truth and the HUD should render list(status='pending')
    when it can. This adapter exists so Phase 1 can ship on the
    existing banner before a queue UI lands.
    """

    def __init__(self, show: Callable[[str, str], None],
                 hide: Optional[Callable[[], None]] = None):
        self._show, self._hide = show, hide

    def notify_pending(self, record: dict) -> None:
        self._show(f"Approve: {record['action']}",
                   record.get("summary") or record.get("url") or "")

    def notify_resolved(self, record: dict) -> None:
        if self._hide:
            self._hide()


class ApprovalQueue:
    def __init__(self, path=None,
                 default_timeout: float = DEFAULT_TIMEOUT_SECONDS,
                 ui_hook: Optional[ApprovalUIHook] = None,
                 clock: Callable[[], float] = time.time):
        self.path = Path(path) if path else None
        self.default_timeout = float(default_timeout)
        self._ui_hook = ui_hook
        self._clock = clock
        self._lock = threading.RLock()
        self._records: dict = {}
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._load()

    # ------------------------------------------------------------ hooks
    def bind_ui_hook(self, hook: Optional[ApprovalUIHook]) -> None:
        self._ui_hook = hook

    def _notify(self, method: str, record: dict) -> None:
        if self._ui_hook is None:
            return
        try:
            getattr(self._ui_hook, method)(dict(record))
        except Exception:
            pass  # a broken banner must never approve or block

    # ------------------------------------------------------- persistence
    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        now = self._clock()
        for record in data if isinstance(data, list) else []:
            if not isinstance(record, dict) or "id" not in record:
                continue
            if record.get("status") == PENDING \
                    and now >= float(record.get("expires_at", 0)):
                record["status"] = EXPIRED
                record["resolved_at"] = now
                record["resolved_by"] = "timeout-on-load"
            self._records[record["id"]] = record

    def _save(self) -> None:
        if not self.path:
            return
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(list(self._records.values()), indent=2),
                       encoding="utf-8")
        os.replace(tmp, self.path)

    # -------------------------------------------------------------- API
    def create(self, action: str, url: str = "", summary: str = "",
               detail=None, timeout: Optional[float] = None) -> dict:
        """Queue a gated action, or auto-approve a read/browse action.

        Returns the record. Callers execute only when
        record['status'] in (APPROVED, AUTO_APPROVED) — and for gated
        actions, only after consume() succeeds at execution time.
        """
        now = self._clock()
        gated = requires_approval(action)
        record = {
            "id": uuid.uuid4().hex,
            "action": str(action),
            "url": redact_url(url) if url else "",
            "summary": str(summary or "")[:500],
            "detail": redact(detail) if detail is not None else {},
            "status": PENDING if gated else AUTO_APPROVED,
            "created_at": now,
            "expires_at": now + (self.default_timeout
                                 if timeout is None else float(timeout)),
            "resolved_at": None if gated else now,
            "resolved_by": None if gated else "policy:auto",
        }
        with self._lock:
            self._records[record["id"]] = record
            self._save()
        if gated:
            self._notify("notify_pending", record)
        return dict(record)

    # request() reads better at browser-core call sites.
    request = create

    def _expire_locked(self, record: dict) -> bool:
        if record["status"] == PENDING \
                and self._clock() >= float(record["expires_at"]):
            record["status"] = EXPIRED
            record["resolved_at"] = self._clock()
            record["resolved_by"] = "timeout"
            self._save()
            self._notify("notify_resolved", record)
            return True
        return False

    def get(self, request_id: str) -> Optional[dict]:
        with self._lock:
            record = self._records.get(request_id)
            if record is None:
                return None
            self._expire_locked(record)
            return dict(record)

    def list(self, status: Optional[str] = None) -> list:
        with self._lock:
            records = []
            for record in self._records.values():
                self._expire_locked(record)
                if status is None or record["status"] == status:
                    records.append(dict(record))
            return sorted(records, key=lambda r: r["created_at"])

    def _resolve(self, request_id: str, status: str, actor: str) -> dict:
        with self._lock:
            record = self._records.get(request_id)
            if record is None:
                raise KeyError(f"unknown approval id: {request_id}")
            self._expire_locked(record)
            if record["status"] != PENDING:
                raise ValueError(
                    f"approval {request_id} already {record['status']}")
            record["status"] = status
            record["resolved_at"] = self._clock()
            record["resolved_by"] = str(actor)
            self._save()
            resolved = dict(record)
        self._notify("notify_resolved", resolved)
        return resolved

    def approve(self, request_id: str, actor: str = "user") -> dict:
        return self._resolve(request_id, APPROVED, actor)

    def deny(self, request_id: str, actor: str = "user") -> dict:
        return self._resolve(request_id, DENIED, actor)

    def expire_stale(self) -> int:
        count = 0
        with self._lock:
            for record in self._records.values():
                if self._expire_locked(record):
                    count += 1
        return count

    def check(self, request_id: str) -> bool:
        """True only for approved / auto-approved. Expired = denied."""
        record = self.get(request_id)
        return bool(record and record["status"] in (APPROVED, AUTO_APPROVED))

    def consume(self, request_id: str) -> bool:
        """Single-use gate at execution time. True exactly once for an
        approved request; False for pending/denied/expired/replayed."""
        with self._lock:
            record = self._records.get(request_id)
            if record is None:
                return False
            self._expire_locked(record)
            if record["status"] == AUTO_APPROVED:
                return True  # reads are not single-use
            if record["status"] != APPROVED:
                return False
            record["status"] = CONSUMED
            record["resolved_by"] = "consumed"
            self._save()
            return True

    def wait(self, request_id: str, timeout: Optional[float] = None,
             poll_seconds: float = 0.25) -> bool:
        """Block until resolved or timeout (default: until expiry).
        Returns check() — timeout therefore means deny."""
        deadline = self._clock() + (
            self.default_timeout if timeout is None else float(timeout))
        while True:
            record = self.get(request_id)
            if record is None:
                return False
            if record["status"] != PENDING:
                return record["status"] in (APPROVED, AUTO_APPROVED)
            if self._clock() >= deadline:
                return False
            time.sleep(min(poll_seconds, max(deadline - self._clock(), 0.01)))
