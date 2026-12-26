"""
core/verification.py — post-action verification for tool dispatch.

THE PROBLEM
    Tool handlers mostly return a sentence claiming success ("Message sent",
    "Opened Spotify", "Reminder set").  Dispatch used to repeat that claim as
    fact: the execution tracker said COMPLETED and the assistant said
    "completed" whether or not anything actually happened.  Several handlers
    cannot even know — GUI keystroke automation presses Enter and hopes — and
    a few actively swallow the evidence (a save that failed, a command the
    provider rejected, a JSON ``{"success": false}`` read as a plain string).

THE DESIGN
    After a tool runs, dispatch asks this module one question: *can we check
    that the claimed state change really happened, and what did the check
    find?*  The answer is one of four structured outcomes:

    - ``verified``        an independent re-read confirms the new state
                          (file on disk with the right content, device
                          reporting the requested state, process running,
                          calendar event present, device acknowledgement…).
    - ``unverified``      the action ran but no confirmation is available
                          (GUI automation, background work still in flight,
                          a confirmation banner still waiting, no verifier
                          registered).  This is NOT a failure and must never
                          be spoken as success.
    - ``failed``          the action reported failure, refused / no-opped,
                          or a re-read contradicts the claim (file missing,
                          device still off, process still running).
    - ``not_applicable``  read-only tool; there is no state change to check.

    Verifiers are registered per tool name in a registry so new tools can
    opt in without touching dispatch::

        from core.verification import register_verifier, VerificationResult, VERIFIED

        def check_my_tool(ctx):
            ...re-read the world...
            return VerificationResult(VERIFIED, "state_reread", "…")

        register_verifier("my_tool", check_my_tool, capture=my_capture)

    ``capture`` (optional) snapshots pre-action state before dispatch runs
    the tool; the verifier receives it as ``ctx.pre``.  A verifier may return
    ``None`` to fall through to the default classification.  Verification
    itself never raises into dispatch: a verifier that blows up yields
    ``unverified`` (the check failed, not necessarily the action).

    Some actions already re-read state internally (the smart-home service).
    They hand their evidence to dispatch through
    :func:`set_pending_verification` instead of being checked twice.

    Nothing here performs the action again, bypasses a confirmation gate, or
    records secrets: expected/observed payloads are redacted and truncated,
    and message/file contents are never copied into them.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from core.execution_trace import is_failure_result, redact_secrets

VERIFIED = "verified"
UNVERIFIED = "unverified"
FAILED = "failed"
NOT_APPLICABLE = "not_applicable"
STATUSES = {VERIFIED, UNVERIFIED, FAILED, NOT_APPLICABLE}

# Keys whose values must never ride along in expected/observed, on top of
# execution_trace.redact_secrets (tokens/passwords/…).
_EXTRA_SECRET_KEY = re.compile(
    r"(pairing|code|content|message|body|text|pin|secret|credential)",
    re.IGNORECASE,
)
_MAX_OBSERVED_CHARS = 240


def _sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(k): "[REDACTED]" if _EXTRA_SECRET_KEY.search(str(k)) else _sanitize(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize(v) for v in value[:12]]
    if isinstance(value, str):
        return redact_secrets(value)[:_MAX_OBSERVED_CHARS]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_secrets(str(value))[:_MAX_OBSERVED_CHARS]


@dataclass
class VerificationResult:
    status: str
    method: str
    detail: str
    expected: Any = None
    observed: Any = None
    attempts: int = 1

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            self.status = UNVERIFIED
        self.detail = str(self.detail or "").strip()

    @property
    def is_verified(self) -> bool:
        return self.status == VERIFIED

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "method": self.method,
            "detail": _sanitize(self.detail),
            "expected": _sanitize(self.expected),
            "observed": _sanitize(self.observed),
            "attempts": self.attempts,
        }

    def note(self) -> str:
        """Bracketed suffix appended to the tool result text.

        This is what the Live model vocalises and what text callers read, so
        it has to carry the honesty distinction on its own.
        """
        label = {
            VERIFIED: "Verified",
            UNVERIFIED: "Unverified",
            FAILED: "Verification failed",
            NOT_APPLICABLE: "Verification not applicable",
        }[self.status]
        return f"[{label}: {self.detail}]" if self.detail else f"[{label}]"

    def summary(self, tool: str) -> str:
        """One spoken/text sentence; never claims unverified success."""
        name = str(tool or "tool").replace("_", " ")
        if self.status == VERIFIED:
            return f"{name} completed — verified: {self.detail}"
        if self.status == UNVERIFIED:
            return f"{name} ran, but I couldn't verify it worked. {self.detail}".strip()
        if self.status == FAILED:
            return f"{name} failed verification: {self.detail}"
        return f"{name} completed."


def verified(method: str, detail: str, **kw: Any) -> VerificationResult:
    return VerificationResult(VERIFIED, method, detail, **kw)


def unverified(method: str, detail: str, **kw: Any) -> VerificationResult:
    return VerificationResult(UNVERIFIED, method, detail, **kw)


def failed(method: str, detail: str, **kw: Any) -> VerificationResult:
    return VerificationResult(FAILED, method, detail, **kw)


def not_applicable(detail: str = "Read-only tool; no state change to verify.") -> VerificationResult:
    return VerificationResult(NOT_APPLICABLE, "read_only", detail)


@dataclass
class VerificationContext:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    result: Any = None
    pre: Any = None
    hooks: dict[str, Any] = field(default_factory=dict)
    sleeper: Callable[[float], None] = time.sleep

    @property
    def result_text(self) -> str:
        return self.result if isinstance(self.result, str) else ""

    def hook(self, name: str) -> Optional[Callable[..., Any]]:
        fn = self.hooks.get(name)
        return fn if callable(fn) else None

    def poll(self, check: Callable[[], Any], *, attempts: int, delay: float):
        """Call ``check`` until it returns a truthy value or attempts run out.

        Returns ``(value, attempts_used)``.  ``check`` returning ``None``
        means "cannot tell" and stops polling immediately — that is an
        unverified outcome, not something retries can fix.
        """
        value = None
        for attempt in range(1, max(1, attempts) + 1):
            value = check()
            if value is None or value:
                return value, attempt
            if attempt < attempts:
                self.sleeper(delay)
        return value, max(1, attempts)


Verifier = Callable[[VerificationContext], Optional[VerificationResult]]
Capture = Callable[[str, dict[str, Any], dict[str, Any]], Any]


class VerifierRegistry:
    """Tool-name → (verifier, optional pre-state capture) registry."""

    def __init__(self) -> None:
        self._verifiers: dict[str, Verifier] = {}
        self._captures: dict[str, Capture] = {}

    def register(
        self,
        names: str | Iterable[str],
        verifier: Verifier,
        capture: Optional[Capture] = None,
        *,
        replace: bool = False,
    ) -> None:
        if isinstance(names, str):
            names = [names]
        for name in names:
            key = str(name).strip().lower()
            if not key:
                continue
            if key in self._verifiers and not replace:
                raise ValueError(f"verifier already registered for {key!r}")
            self._verifiers[key] = verifier
            if capture is not None:
                self._captures[key] = capture

    def has(self, tool: str) -> bool:
        return str(tool or "").strip().lower() in self._verifiers

    def capture(self, tool: str, args: dict[str, Any], hooks: dict[str, Any]) -> Any:
        fn = self._captures.get(str(tool or "").strip().lower())
        if fn is None:
            return None
        try:
            return fn(tool, dict(args or {}), hooks or {})
        except Exception:
            return None  # a broken snapshot must not block the action

    def verify(self, ctx: VerificationContext) -> VerificationResult:
        return _verify_with_registry(self, ctx)


# ---------------------------------------------------------------------------
# Evidence handed over by an action that already re-read state itself
# (smart-home service).  ContextVar so concurrent tool calls cannot cross.
# ---------------------------------------------------------------------------

_pending: contextvars.ContextVar[Optional[dict[str, Any]]] = contextvars.ContextVar(
    "helios_pending_verification", default=None
)


def set_pending_verification(payload: dict[str, Any] | VerificationResult | None) -> None:
    if isinstance(payload, VerificationResult):
        payload = payload.to_dict()
    _pending.set(dict(payload) if isinstance(payload, dict) else None)


def pop_pending_verification() -> Optional[VerificationResult]:
    payload = _pending.get()
    _pending.set(None)
    if not isinstance(payload, dict) or payload.get("status") not in STATUSES:
        return None
    return VerificationResult(
        status=payload["status"],
        method=str(payload.get("method") or "action_reported"),
        detail=str(payload.get("detail") or ""),
        expected=payload.get("expected"),
        observed=payload.get("observed"),
        attempts=int(payload.get("attempts") or 1),
    )


# ---------------------------------------------------------------------------
# Classification helpers
# ---------------------------------------------------------------------------

_READ_ONLY_TOOLS = {
    "recall_memory", "get_sensorium_telemetry", "check_instagram_messages",
    "instagram_get_user_info", "weather_report", "web_search", "flight_finder",
    "file_read", "glob", "grep", "mcp_status", "skill_list", "todo_read",
    "connect_list_devices", "connect_get_device", "connect_get_capabilities",
    "daily_briefing", "briefing", "screen_process", "clipboard_processor",
    "calorie_counter", "nutrition_scan", "food_analysis", "pushup_counter",
    "workout_tracker", "rep_counter", "reverse_engineer", "re",
    "remake_app", "decompile_binary", "extract_api", "background_monitor",
    "skill_execute", "geospatial_globe", "system_diagnostics", "diagnostics",
    "os_hardware", "hardware_control", "ram_hogs",
}

# action value → read-only, for tools that mix reads and writes.
_READ_ONLY_ACTIONS: dict[str, set[str]] = {
    "file_controller": {"list", "read", "find", "largest", "disk_usage",
                        "preview_organize", "organize_preview", "preview",
                        "find_duplicates", "duplicates", "dupes", "info"},
    "calendar_scheduler": {"list", "list_events", "upcoming", "get_upcoming",
                           "check_day", "today", "tomorrow"},
    "calendar": {"list", "list_events", "upcoming", "get_upcoming", "check_day"},
    "system_manager": {"status", "health", ""},
    "manage_local_model": {"status"},
    "git_manager": {"status", "diff", "changes", "diff_staged", "diff_cached",
                    "log", "branch"},
    "undo": {"list"},
    "dynamic_skill": {"list"},
    "skill_forge": {"list"},
    "spotify_controller": {"get_now_playing", "get_playlists", "get_queue",
                           "get_devices", "now_playing"},
    "spotify": {"get_now_playing", "get_playlists", "get_queue", "get_devices"},
    "music": {"get_now_playing", "get_playlists", "get_queue", "get_devices"},
    "computer_control": {"copy", "screenshot_info", "wait", "screen_find"},
}

_WORKSPACE_READ_ACTIONS = {
    ("gmail", "list"), ("gmail", "messages"), ("gmail", "inbox"),
    ("gmail", "get_messages"), ("gmail", "unread"), ("gmail", "check_unread"),
    ("gmail", "search"), ("gmail", "find"), ("gmail", "read"),
    ("gmail", "get"), ("gmail", "view"),
    ("calendar", "list"), ("calendar", "upcoming"), ("calendar", "events"),
    ("calendar", "check"),
    ("drive", "search"), ("drive", "find"), ("drive", "list"),
    ("drive", "read"), ("drive", "open"), ("drive", "view"),
}


def _action_of(args: dict[str, Any]) -> str:
    return str((args or {}).get("action") or "").strip().lower().replace("-", "_")


def is_read_only(tool: str, args: dict[str, Any]) -> bool:
    name = str(tool or "").strip().lower()
    if name in _READ_ONLY_TOOLS:
        # system_diagnostics doubles as kill/brightness via aliases handled
        # by their own tool names; the plain name is read-only unless the
        # action says otherwise.
        if name in ("system_diagnostics", "diagnostics", "hardware_control"):
            return _action_of(args) not in ("kill", "brightness")
        return True
    if name in ("google_workspace", "gmail", "google_calendar", "google_drive",
                "workspace") or name.startswith("workspace_"):
        service = str((args or {}).get("service") or "").strip().lower()
        action = re.sub(r"^(workspace_|gmail_|calendar_|drive_)", "", _action_of(args))
        if not service:
            service = ("gmail" if any(w in action for w in ("gmail", "email", "mail"))
                       else "calendar" if any(w in action for w in ("calendar", "event", "schedule"))
                       else "drive" if any(w in action for w in ("drive", "file"))
                       else "gmail")
        return (service, action) in _WORKSPACE_READ_ACTIONS
    actions = _READ_ONLY_ACTIONS.get(name)
    if actions is not None:
        return _action_of(args) in actions
    return False


# Results that mean "nothing happened": validation refusals, unknown
# actions, access denials.  Matched at the start of a short result so a
# document that merely contains the phrase is not misread.  Only applied
# when no registered verifier produced a verdict.
_REFUSAL_PREFIXES = (
    "please specify", "please provide", "i need both", "i need a ",
    "unknown action", "unknown tool", "unknown calendar action",
    "unknown google workspace", "unknown gmail action", "unknown drive action",
    "access denied", "permission denied", "protected directory",
    "not found:", "file not found", "source not found", "no destination",
    "no matching", "no new name", "no text provided", "no key specified",
    "unsupported os", "unsupported action", "unsupported map action",
    "could not find a matching", "could not open", "could not create",
    "could not delete", "could not move", "could not copy",
    "could not rename", "could not write", "could not set volume",
    "could not schedule", "couldn't schedule", "couldn't understand",
    "i couldn't", "i could not", "choose start", "choose forge",
    "describe the capability", "recipient email address",
    "pyautogui is not installed", "psutil library is not installed",
    "send2trash is not installed", "there is nothing to undo",
    "you must provide", "a file named", "already exists here",
    "legacy .doc files are not supported", "no system handler",
    "is not implemented", "not implemented:",
)

_BACKGROUND_PREFIXES = (
    "task started", "started creating", "initiated background",
    "vision module activated", "started (id:", "task initiated",
)


def _structured_failure(result: Any) -> Optional[str]:
    """Failure evidence carried inside the result itself, or None."""
    if isinstance(result, dict):
        if result.get("success") is False:
            return str(result.get("error") or result.get("message") or "success=false")
        if str(result.get("status", "")).lower() in ("failed", "failure", "error"):
            return str(result.get("error") or result.get("message") or "status=failed")
        if result.get("error"):
            return str(result["error"])
        return None
    if isinstance(result, str):
        text = result.strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                return _structured_failure(parsed)
        m = re.search(r"\[Process finished with exit code (-?\d+)\]", text)
        if m and int(m.group(1)) != 0:
            return f"process exited with code {m.group(1)}"
        if is_failure_result(text):
            return text.splitlines()[0][:200] if text else "tool reported failure"
    return None


def _verify_with_registry(registry: VerifierRegistry, ctx: VerificationContext) -> VerificationResult:
    tool = str(ctx.tool or "").strip().lower()
    ctx.tool = tool
    ctx.args = dict(ctx.args or {})

    pending = pop_pending_verification()
    if pending is not None:
        return pending

    failure = _structured_failure(ctx.result)
    if failure is not None:
        return failed("result_reported_failure", failure)

    text = ctx.result_text.strip()
    if "[CONFIRMATION_PENDING]" in text:
        return unverified(
            "confirmation_pending",
            "waiting for on-screen confirmation; the action has not run yet",
        )

    verifier = registry._verifiers.get(tool)
    if verifier is None and tool.startswith("workspace_"):
        verifier = registry._verifiers.get("google_workspace")
    if verifier is not None:
        try:
            verdict = verifier(ctx)
        except Exception as exc:  # the check broke, not necessarily the action
            return unverified("verifier_error", f"verification check failed to run: {exc}")
        if verdict is not None:
            return verdict

    if is_read_only(tool, ctx.args):
        return not_applicable()

    lowered = text.lower()
    if lowered.startswith(_REFUSAL_PREFIXES) and len(text) < 400:
        return failed("result_reported_noop", text.splitlines()[0][:200])
    if lowered.startswith(_BACKGROUND_PREFIXES) or "started in the background" in lowered[:200]:
        return unverified(
            "background_started",
            "work was started in the background; completion has not been confirmed",
        )
    if not text and not isinstance(ctx.result, (dict, list)):
        return unverified("no_result", "the tool returned no result to check against")
    return unverified(
        "no_verifier",
        f"no post-action check is registered for {tool or 'this tool'}; "
        "the result is the tool's own claim",
    )


# ---------------------------------------------------------------------------
# Shared re-read helpers
# ---------------------------------------------------------------------------

_HASH_LIMIT = 2_000_000


def _snapshot_path(path: Path) -> dict[str, Any]:
    try:
        if not path.exists():
            return {"exists": False}
        stat = path.stat()
        snap: dict[str, Any] = {
            "exists": True,
            "is_dir": path.is_dir(),
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
        }
        if path.is_file() and stat.st_size <= _HASH_LIMIT:
            snap["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        return snap
    except Exception:
        return {"exists": None}


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="strict")
    except Exception:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return None


def _candidate_paths(raw: str, cwd: Any) -> list[Path]:
    """Paths a claude-tools style file argument may resolve to.

    Mirrors ClaudeCodeTools: absolute as-is; relative to ``cwd`` when given;
    otherwise the developer workspace, which is the process CWD when it
    looks like the project and ~/Desktop/Helios-AiProjects when it does not.
    Both candidates are checked rather than importing the tool module
    (whose import creates directories).
    """
    p = Path(str(raw or "")).expanduser()
    if p.is_absolute():
        return [p]
    if cwd:
        return [(Path(str(cwd)).expanduser() / p)]
    return [Path.cwd() / p, Path.home() / "Desktop" / "Helios-AiProjects" / p]


def _capture_candidates(tool: str, args: dict[str, Any], hooks: dict[str, Any]) -> Any:
    raw = args.get("file_path") or args.get("path") or ""
    return {str(p): _snapshot_path(p) for p in _candidate_paths(str(raw), args.get("cwd"))}


def _verify_file_write(ctx: VerificationContext) -> VerificationResult:
    raw = str(ctx.args.get("file_path") or "")
    content = ctx.args.get("content")
    if not raw:
        return failed("file_reread", "no file_path was given, so nothing was written")
    candidates = _candidate_paths(raw, ctx.args.get("cwd"))
    for path in candidates:
        if not path.is_file():
            continue
        if isinstance(content, str):
            if _read_text(path) == content:
                return verified(
                    "file_reread",
                    f"{path.name} exists on disk with the written content "
                    f"({len(content.encode('utf-8'))} bytes)",
                    expected={"path": str(path), "bytes": len(content.encode("utf-8"))},
                    observed={"exists": True, "size": path.stat().st_size},
                )
        else:
            return verified("file_reread", f"{path.name} exists on disk",
                            observed={"exists": True, "size": path.stat().st_size})
    existing = [p for p in candidates if p.exists()]
    if existing:
        return failed(
            "file_reread",
            f"{existing[0].name} exists but its content does not match what was written",
            expected={"path": str(existing[0])},
            observed={"exists": True, "size": existing[0].stat().st_size},
        )
    return failed(
        "file_reread",
        f"no file was created at {candidates[0]}",
        expected={"path": str(candidates[0])},
        observed={"exists": False},
    )


def _verify_file_edit(ctx: VerificationContext) -> VerificationResult:
    raw = str(ctx.args.get("file_path") or "")
    new_string = ctx.args.get("new_string")
    if not raw or not isinstance(new_string, str):
        return failed("file_reread", "file_path/new_string missing; no edit was made")
    for path in _candidate_paths(raw, ctx.args.get("cwd")):
        if not path.is_file():
            continue
        text = _read_text(path)
        if text is None:
            return unverified("file_reread", f"{path.name} could not be re-read as text")
        pre = (ctx.pre or {}).get(str(path)) or {}
        changed = pre.get("sha256") != hashlib.sha256(path.read_bytes()).hexdigest() \
            if path.stat().st_size <= _HASH_LIMIT else None
        if new_string in text and changed:
            return verified("file_reread",
                            f"{path.name} changed on disk and contains the new text",
                            expected={"path": str(path)},
                            observed={"exists": True, "changed": True})
        if new_string in text and changed is False:
            return unverified(
                "file_reread",
                f"{path.name} already contained the new text and did not change; "
                "the edit may not have been applied",
                observed={"exists": True, "changed": False},
            )
        if new_string not in text:
            return failed("file_reread",
                          f"{path.name} does not contain the new text after the edit",
                          expected={"path": str(path)},
                          observed={"exists": True, "contains_new_text": False})
        return verified("file_reread", f"{path.name} contains the new text",
                        observed={"exists": True})
    return failed("file_reread", f"edited file not found: {raw}",
                  observed={"exists": False})


def _resolve_file_controller_target(args: dict[str, Any]) -> tuple[Path, Path]:
    """(target, destination) resolved the way actions.file_controller does."""
    from actions.file_controller import _resolve_path

    base = _resolve_path(str(args.get("path") or "desktop"))
    name = str(args.get("name") or "")
    target = (base / name) if name else base
    destination = _resolve_path(str(args.get("destination") or "")) \
        if args.get("destination") else Path("")
    return target, destination


def _capture_file_controller(tool: str, args: dict[str, Any], hooks: dict[str, Any]) -> Any:
    target, destination = _resolve_file_controller_target(args)
    snap = {"target": _snapshot_path(target), "target_path": str(target)}
    if str(destination):
        dst = destination / target.name if destination.is_dir() else destination
        snap["destination"] = _snapshot_path(dst)
        snap["destination_path"] = str(dst)
    if args.get("new_name"):
        snap["renamed_path"] = str(target.parent / str(args["new_name"]))
        snap["renamed"] = _snapshot_path(target.parent / str(args["new_name"]))
    return snap


def _verify_file_controller(ctx: VerificationContext) -> Optional[VerificationResult]:
    action = _action_of(ctx.args)
    if action in _READ_ONLY_ACTIONS["file_controller"]:
        return not_applicable()
    if action in ("organize_desktop", "organize_folder", "organize",
                  "undo_organize", "organize_undo", "undo"):
        return unverified(
            "no_manifest",
            "the organizer does not return a move manifest to check against",
        )
    try:
        target, destination = _resolve_file_controller_target(ctx.args)
    except Exception as exc:
        return unverified("file_reread", f"could not resolve the target path: {exc}")
    pre = ctx.pre or {}
    content = ctx.args.get("content")

    if action in ("create_file", "write"):
        if not target.is_file():
            return failed("file_reread", f"{target.name} was not created",
                          expected={"path": str(target)}, observed={"exists": False})
        if isinstance(content, str) and content:
            text = _read_text(target)
            append = bool(ctx.args.get("append")) and action == "write"
            ok = text is not None and (text.endswith(content) if append else text == content)
            if not ok:
                return failed("file_reread",
                              f"{target.name} exists but its content does not match",
                              observed={"exists": True, "size": target.stat().st_size})
        return verified("file_reread", f"{target.name} exists on disk with the written content",
                        observed={"exists": True, "size": target.stat().st_size})

    if action == "create_folder":
        if target.is_dir():
            return verified("file_reread", f"folder {target.name} exists",
                            observed={"exists": True, "is_dir": True})
        return failed("file_reread", f"folder {target.name} was not created",
                      observed={"exists": target.exists()})

    if action == "delete":
        if target.exists():
            return failed("file_reread", f"{target.name} is still there after delete",
                          observed={"exists": True})
        if (pre.get("target") or {}).get("exists") is False:
            return failed("file_reread",
                          f"{target.name} did not exist before the delete; nothing was deleted",
                          observed={"exists": False})
        return verified("file_reread", f"{target.name} is gone from its folder",
                        observed={"exists": False})

    if action in ("move", "copy"):
        dst = destination / target.name if destination.is_dir() else destination
        if not str(destination):
            return failed("file_reread", "no destination was given; nothing was moved or copied")
        if not dst.exists():
            return failed("file_reread", f"{target.name} is not at the destination",
                          expected={"path": str(dst)}, observed={"exists": False})
        if action == "move" and target.exists():
            return failed("file_reread",
                          f"{target.name} exists at the destination but the original is still there",
                          observed={"destination_exists": True, "source_exists": True})
        return verified("file_reread",
                        f"{target.name} is at {dst.parent.name}/"
                        + (" and the original is gone" if action == "move" else ""),
                        observed={"destination_exists": True,
                                  "source_exists": target.exists()})

    if action == "rename":
        new_name = str(ctx.args.get("new_name") or "")
        if not new_name:
            return failed("file_reread", "no new name was given; nothing was renamed")
        renamed = target.parent / new_name
        if renamed.exists() and not target.exists():
            return verified("file_reread", f"renamed to {new_name} on disk",
                            observed={"renamed_exists": True, "original_exists": False})
        return failed("file_reread",
                      f"rename did not take effect (new exists: {renamed.exists()}, "
                      f"original exists: {target.exists()})",
                      observed={"renamed_exists": renamed.exists(),
                                "original_exists": target.exists()})

    return None  # unknown action: fall through to refusal/default handling


_ARTIFACT_EXTS = ("pdf", "docx", "xlsx", "pptx", "png", "jpg", "jpeg", "mp4",
                  "html", "ics", "md", "txt", "json", "csv")
_PATH_IN_TEXT = re.compile(
    r"([A-Za-z]:\\[^\s\"'<>`]+|/[^\s\"'<>`]+|~[/\\][^\s\"'<>`]+)"
    r"\.(?:" + "|".join(_ARTIFACT_EXTS) + r")\b",
    re.IGNORECASE,
)


def _paths_in_result(text: str) -> list[Path]:
    paths = []
    for m in _PATH_IN_TEXT.finditer(text or ""):
        raw = m.group(0).rstrip(".,;:)")
        paths.append(Path(raw).expanduser())
    return paths


def _verify_artifact(ctx: VerificationContext) -> VerificationResult:
    """Document/image builders: the claimed output file must exist, be
    non-empty, and (when it pre-existed) have actually changed."""
    candidates: list[Path] = []
    for key in ("file_path", "output_path", "path", "target_path"):
        if ctx.args.get(key):
            candidates.extend(_candidate_paths(str(ctx.args[key]), ctx.args.get("cwd")))
    candidates.extend(_paths_in_result(ctx.result_text))
    seen: set[str] = set()
    unique = [p for p in candidates if not (str(p) in seen or seen.add(str(p)))]
    if not unique:
        return unverified(
            "artifact_reread",
            "the tool did not report an output file path to check",
        )
    pre = ctx.pre or {}
    for path in unique:
        if path.is_file() and path.stat().st_size > 0:
            before = pre.get(str(path)) or {}
            if before.get("exists") and before.get("mtime_ns") == path.stat().st_mtime_ns \
                    and before.get("size") == path.stat().st_size:
                return unverified(
                    "artifact_reread",
                    f"{path.name} exists but is unchanged from before the tool ran",
                    observed={"exists": True, "size": path.stat().st_size, "changed": False},
                )
            return verified(
                "artifact_reread",
                f"{path.name} exists on disk ({path.stat().st_size} bytes)",
                expected={"path": str(path)},
                observed={"exists": True, "size": path.stat().st_size},
            )
    return failed(
        "artifact_reread",
        f"reported output file does not exist or is empty: {unique[0]}",
        expected={"path": str(unique[0])},
        observed={"exists": unique[0].exists()},
    )


def _capture_artifact(tool: str, args: dict[str, Any], hooks: dict[str, Any]) -> Any:
    snap: dict[str, Any] = {}
    for key in ("file_path", "output_path", "path", "target_path"):
        if args.get(key):
            for p in _candidate_paths(str(args[key]), args.get("cwd")):
                snap[str(p)] = _snapshot_path(p)
    return snap


# ---------------------------------------------------------------------------
# Processes / apps
# ---------------------------------------------------------------------------

def _normalize_proc(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower().replace(".exe", ""))


def _default_process_running(app_name: str) -> Optional[bool]:
    """True/False from the process table, None when it cannot be read.

    Deliberately stricter than actions.open_app._is_running, which returns
    True when psutil is missing and substring-matches both ways — that is a
    claim, not a check.
    """
    try:
        import psutil
    except Exception:
        return None
    try:
        from actions.open_app import _normalize

        wanted = {_normalize_proc(app_name), _normalize_proc(_normalize(app_name))}
    except Exception:
        wanted = {_normalize_proc(app_name)}
    wanted.discard("")
    if not wanted:
        return None
    try:
        for proc in psutil.process_iter(["name"]):
            try:
                pname = _normalize_proc(proc.info.get("name") or "")
            except Exception:
                continue
            if pname and any(pname == w or (len(w) >= 5 and pname.startswith(w))
                             for w in wanted):
                return True
    except Exception:
        return None
    return False


# Apps whose process name is predictable enough that absence after polling
# means the launch really did not happen.  Anything else (UWP apps, shell
# protocol handlers, renamed binaries) stays unverified instead of failed.
_KNOWN_PROCESS_APPS = {
    "chrome", "googlechrome", "firefox", "spotify", "discord", "telegram",
    "whatsapp", "notepad", "vlc", "steam", "slack", "zoom", "edge",
    "msedge", "brave", "obsidian", "notion", "blender", "code", "winword",
    "excel", "powerpnt", "taskmgr", "cmd", "powershell",
}


def _verify_open_app(ctx: VerificationContext) -> VerificationResult:
    app = str(ctx.args.get("app_name") or ctx.args.get("app") or "").strip()
    if not app:
        return failed("process_reread", "no app name was given; nothing was opened")
    checker = ctx.hook("process_running") or _default_process_running
    value, attempts = ctx.poll(lambda: checker(app), attempts=6, delay=0.5)
    if value is None:
        return unverified("process_reread",
                          f"the process table could not be read to confirm {app} launched",
                          attempts=attempts)
    if value:
        was_running = bool((ctx.pre or {}).get("was_running"))
        return verified(
            "process_reread",
            f"a {app} process is running"
            + (" (it was already running before)" if was_running else ""),
            expected={"app": app, "running": True},
            observed={"running": True, "was_running_before": was_running},
            attempts=attempts,
        )
    if _normalize_proc(app) in _KNOWN_PROCESS_APPS:
        return failed("process_reread",
                      f"no {app} process appeared after launch",
                      expected={"app": app, "running": True},
                      observed={"running": False}, attempts=attempts)
    return unverified(
        "process_reread",
        f"no process matching {app} was found; it may run under a different name",
        observed={"running": False}, attempts=attempts,
    )


def _capture_open_app(tool: str, args: dict[str, Any], hooks: dict[str, Any]) -> Any:
    app = str(args.get("app_name") or args.get("app") or "").strip()
    checker = hooks.get("process_running") if callable(hooks.get("process_running")) \
        else _default_process_running
    try:
        return {"was_running": bool(checker(app)) if app else False}
    except Exception:
        return {"was_running": False}


def _default_process_present(pid: Any, name: str) -> Optional[bool]:
    try:
        import psutil
    except Exception:
        return None
    try:
        if pid:
            return psutil.pid_exists(int(pid))
        wanted = _normalize_proc(name)
        for proc in psutil.process_iter(["name"]):
            try:
                if _normalize_proc(proc.info.get("name") or "") == wanted:
                    return True
            except Exception:
                continue
        return False
    except Exception:
        return None


def _verify_kill(ctx: VerificationContext) -> Optional[VerificationResult]:
    action = _action_of(ctx.args)
    if ctx.tool == "system_manager" and action not in ("kill",):
        return not_applicable()
    if ctx.tool in ("system_diagnostics", "diagnostics", "hardware_control") \
            and action == "brightness":
        return _verify_brightness(ctx)
    pid = ctx.args.get("pid")
    name = str(ctx.args.get("process_name") or ctx.args.get("name") or "").strip()
    if not pid and not name:
        return failed("process_reread", "no pid or process name was given; nothing was closed")
    checker = ctx.hook("process_present") or _default_process_present
    value, attempts = ctx.poll(lambda: checker(pid, name), attempts=6, delay=0.3)
    label = name or f"pid {pid}"
    if value is None:
        return unverified("process_reread",
                          f"the process table could not be read to confirm {label} closed",
                          attempts=attempts)
    if value:
        return failed("process_reread", f"{label} is still running after the kill",
                      expected={"running": False}, observed={"running": True},
                      attempts=attempts)
    return verified("process_reread", f"{label} is no longer running",
                    expected={"running": False}, observed={"running": False},
                    attempts=attempts)


# ---------------------------------------------------------------------------
# Computer settings (volume / brightness re-reads; the rest is GUI input)
# ---------------------------------------------------------------------------

def _setting_getter(ctx: VerificationContext, kind: str) -> Optional[Callable[[], Any]]:
    hook = ctx.hook(f"{kind}_get")
    if hook is not None:
        return hook
    try:
        from actions import computer_settings as cs

        return cs.volume_get if kind == "volume" else cs.brightness_get
    except Exception:
        return None


def _capture_settings(tool: str, args: dict[str, Any], hooks: dict[str, Any]) -> Any:
    ctx = VerificationContext(tool=tool, args=args, hooks=hooks)
    snap: dict[str, Any] = {}
    for kind in ("volume", "brightness"):
        getter = _setting_getter(ctx, kind)
        try:
            snap[kind] = getter() if getter else None
        except Exception:
            snap[kind] = None
    return snap


def _verify_level(ctx: VerificationContext, kind: str, direction: int,
                  target: Optional[int] = None) -> VerificationResult:
    getter = _setting_getter(ctx, kind)
    if getter is None:
        return unverified(f"{kind}_reread", f"{kind} cannot be read on this platform")

    def read() -> Optional[int]:
        try:
            value = getter()
        except Exception:
            return None
        return int(value) if isinstance(value, (int, float)) else None

    before = (ctx.pre or {}).get(kind)
    value, attempts = ctx.poll(
        lambda: (lambda v: v if v is not None and (
            abs(v - target) <= 2 if target is not None
            else before is None or (v - before) * direction > 0
            or (direction > 0 and before >= 100) or (direction < 0 and before <= 0)
        ) else (None if v is None else False))(read()),
        attempts=3, delay=0.2,
    )
    after = read()
    if after is None:
        return unverified(f"{kind}_reread", f"{kind} could not be read back",
                          attempts=attempts)
    if target is not None:
        if abs(after - target) <= 2:
            return verified(f"{kind}_reread", f"{kind} now reads {after}%",
                            expected={kind: target}, observed={kind: after},
                            attempts=attempts)
        return failed(f"{kind}_reread",
                      f"{kind} reads {after}% after setting it to {target}%",
                      expected={kind: target}, observed={kind: after},
                      attempts=attempts)
    if before is None:
        return unverified(f"{kind}_reread",
                          f"{kind} now reads {after}%, but the previous level "
                          "was not readable, so the change cannot be confirmed",
                          observed={kind: after}, attempts=attempts)
    if (after - before) * direction > 0:
        return verified(f"{kind}_reread", f"{kind} moved {before}% → {after}%",
                        expected={"direction": "up" if direction > 0 else "down"},
                        observed={"before": before, "after": after},
                        attempts=attempts)
    if (direction > 0 and before >= 100) or (direction < 0 and before <= 0):
        return verified(f"{kind}_reread",
                        f"{kind} was already at the limit ({before}%)",
                        observed={"before": before, "after": after},
                        attempts=attempts)
    return failed(f"{kind}_reread",
                  f"{kind} did not change ({before}% → {after}%)",
                  expected={"direction": "up" if direction > 0 else "down"},
                  observed={"before": before, "after": after}, attempts=attempts)


def _verify_brightness(ctx: VerificationContext) -> VerificationResult:
    raw = ctx.args.get("value", ctx.args.get("brightness", ctx.args.get("level")))
    try:
        target = int(raw) if raw is not None else None
    except (TypeError, ValueError):
        target = None
    if target is None:
        return unverified("brightness_reread",
                          "no target brightness was given to check against")
    return _verify_level(ctx, "brightness", 0, target=max(0, min(100, target)))


def _verify_computer_settings(ctx: VerificationContext) -> Optional[VerificationResult]:
    action = _action_of(ctx.args)
    if not action and ctx.args.get("description"):
        # The handler resolves free text itself; without the resolved action
        # there is no specific state to re-read.
        return unverified("gui_input",
                          "the setting was resolved from a description and "
                          "cannot be re-read specifically")
    if action == "volume_set":
        try:
            target = int(ctx.args.get("value") if ctx.args.get("value") is not None else 50)
        except (TypeError, ValueError):
            target = 50
        return _verify_level(ctx, "volume", 0, target=max(0, min(100, target)))
    if action in ("volume_up", "volume_down"):
        return _verify_level(ctx, "volume", 1 if action == "volume_up" else -1)
    if action in ("brightness_up", "brightness_down"):
        return _verify_level(ctx, "brightness", 1 if action == "brightness_up" else -1)
    if action in ("mute", "unmute", "toggle_mute"):
        return unverified("gui_input",
                          "mute state cannot be read back on this platform")
    return unverified(
        "gui_input",
        f"{action or 'that setting'} is keyboard/window input with no readable state",
    )


# ---------------------------------------------------------------------------
# Calendar / reminder / memory / undo / todo — local stores that can be
# re-read after the write.
# ---------------------------------------------------------------------------

def _calendar_events(ctx: VerificationContext) -> Optional[list[dict[str, Any]]]:
    loader = ctx.hook("calendar_events")
    if loader is not None:
        try:
            events = loader()
            return list(events) if isinstance(events, list) else None
        except Exception:
            return None
    try:
        from actions.calendar_scheduler import _load_events

        return _load_events()
    except Exception:
        return None


def _capture_calendar(tool: str, args: dict[str, Any], hooks: dict[str, Any]) -> Any:
    ctx = VerificationContext(tool=tool, args=args, hooks=hooks)
    events = _calendar_events(ctx)
    return {"count": len(events) if events is not None else None,
            "ids": [str(e.get("id")) for e in events] if events else []}


def _verify_calendar(ctx: VerificationContext) -> Optional[VerificationResult]:
    action = _action_of(ctx.args) or "list_events"
    if action in _READ_ONLY_ACTIONS["calendar_scheduler"]:
        return not_applicable()
    if action in ("export_ics", "export"):
        return _verify_artifact(ctx)
    events = _calendar_events(ctx)
    if events is None:
        return unverified("calendar_reread", "the calendar store could not be re-read")
    pre = ctx.pre or {}
    if action in ("add", "add_event", "create", "new", "schedule"):
        title = str(ctx.args.get("title") or ctx.args.get("summary") or "").strip()
        if not title:
            return failed("calendar_reread", "no event title was given; nothing was scheduled")
        try:
            from actions.calendar_scheduler import _parse_date, _parse_time

            date_str = _parse_date(ctx.args.get("date"))
            time_str = _parse_time(ctx.args.get("time"))
        except Exception:
            date_str = str(ctx.args.get("date") or "")
            time_str = str(ctx.args.get("time") or "")
        match = [e for e in events
                 if str(e.get("title", "")).strip().lower() == title.lower()
                 and str(e.get("date")) == date_str
                 and str(e.get("time")) == time_str]
        new_match = [e for e in match if str(e.get("id")) not in set(pre.get("ids") or [])]
        if new_match or (match and pre.get("count") is None):
            return verified("calendar_reread",
                            f"'{title}' is in the calendar store for {date_str} {time_str}",
                            expected={"title": title, "date": date_str, "time": time_str},
                            observed={"present": True, "events": len(events)})
        if match:
            return unverified("calendar_reread",
                              f"an identical '{title}' event already existed; "
                              "a new one was not added",
                              observed={"present": True, "events": len(events)})
        return failed("calendar_reread",
                      f"'{title}' is not in the calendar store after scheduling",
                      expected={"title": title, "date": date_str, "time": time_str},
                      observed={"present": False, "events": len(events)})
    if action in ("delete", "delete_event", "remove", "cancel"):
        event_id = str(ctx.args.get("event_id") or ctx.args.get("id") or "").strip()
        title = str(ctx.args.get("title") or "").strip()
        if not event_id and not title:
            return failed("calendar_reread", "no event id or title was given; nothing was removed")
        still = [e for e in events
                 if (event_id and str(e.get("id")) == event_id)
                 or (title and title.lower() in str(e.get("title", "")).lower())]
        if still:
            return failed("calendar_reread", "the event is still in the calendar store",
                          observed={"present": True, "events": len(events)})
        if pre.get("count") is not None and len(events) >= pre["count"]:
            return failed("calendar_reread",
                          "no event was removed from the calendar store",
                          observed={"events_before": pre["count"], "events": len(events)})
        return verified("calendar_reread", "the event is gone from the calendar store",
                        observed={"present": False, "events": len(events)})
    return None


def _verify_reminder(ctx: VerificationContext) -> VerificationResult:
    date_str = str(ctx.args.get("date") or "")
    time_str = str(ctx.args.get("time") or "")
    if not date_str or not time_str:
        return failed("scheduler_reread", "date/time missing; no reminder was set")
    if not sys.platform.startswith("win"):
        return unverified("scheduler_reread",
                          "reminders use Windows Task Scheduler, which cannot "
                          "be queried on this platform")
    try:
        from datetime import datetime

        target = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
    except ValueError:
        return failed("scheduler_reread", "the date/time could not be parsed; no reminder was set")
    task_name = f"MARKReminder_{target.strftime('%Y%m%d_%H%M')}"
    runner = ctx.hook("command_runner")
    try:
        if runner is not None:
            returncode, _out = runner(["schtasks", "/Query", "/TN", task_name])
        else:
            proc = subprocess.run(
                ["schtasks", "/Query", "/TN", task_name],
                capture_output=True, text=True, timeout=10,
            )
            returncode = proc.returncode
    except Exception as exc:
        return unverified("scheduler_reread",
                          f"Task Scheduler could not be queried: {exc}")
    if returncode == 0:
        return verified("scheduler_reread",
                        f"Task Scheduler holds {task_name}",
                        expected={"task": task_name}, observed={"present": True})
    return failed("scheduler_reread",
                  f"Task Scheduler has no task named {task_name}",
                  expected={"task": task_name}, observed={"present": False})


def _verify_save_memory(ctx: VerificationContext) -> VerificationResult:
    category = str(ctx.args.get("category") or "notes")
    key = str(ctx.args.get("key") or "")
    value = ctx.args.get("value")
    if not key or not value:
        return failed("memory_reread", "key/value missing; nothing was saved to memory")
    loader = ctx.hook("memory_loader")
    try:
        if loader is not None:
            memory = loader()
        else:
            from memory.memory_manager import load_memory

            memory = load_memory()
    except Exception as exc:
        return unverified("memory_reread", f"memory could not be re-read: {exc}")
    entry = ((memory or {}).get(category) or {}).get(key)
    stored = entry.get("value") if isinstance(entry, dict) else entry
    if stored is not None and str(stored).startswith(str(value)[:60]):
        return verified("memory_reread", f"memory holds {category}/{key}",
                        expected={"category": category, "key": key},
                        observed={"present": True})
    return failed("memory_reread", f"memory does not hold {category}/{key} after saving",
                  expected={"category": category, "key": key},
                  observed={"present": stored is not None})


def _undo_history(ctx: VerificationContext) -> Optional[list[str]]:
    hook = ctx.hook("undo_history")
    try:
        if hook is not None:
            return list(hook())
        from core.undo import history

        return history()
    except Exception:
        return None


def _capture_undo(tool: str, args: dict[str, Any], hooks: dict[str, Any]) -> Any:
    ctx = VerificationContext(tool=tool, args=args, hooks=hooks)
    history = _undo_history(ctx)
    return {"depth": len(history) if history is not None else None}


def _verify_undo(ctx: VerificationContext) -> VerificationResult:
    if _action_of(ctx.args) == "list":
        return not_applicable()
    history = _undo_history(ctx)
    before = (ctx.pre or {}).get("depth")
    if history is None or before is None:
        return unverified("undo_stack_reread", "the undo stack could not be re-read")
    if before == 0:
        return failed("undo_stack_reread", "there was nothing on the undo stack to undo",
                      observed={"depth_before": 0})
    if len(history) < before:
        return verified("undo_stack_reread",
                        "the undo entry was consumed and its reversal ran",
                        observed={"depth_before": before, "depth_after": len(history)})
    return unverified("undo_stack_reread",
                      "the undo stack did not shrink; the reversal is unconfirmed",
                      observed={"depth_before": before, "depth_after": len(history)})


def _verify_todo_write(ctx: VerificationContext) -> VerificationResult:
    todos = ctx.args.get("todos")
    if not isinstance(todos, list):
        return failed("todo_reread", "no todo list was given; nothing was stored")
    reader = ctx.hook("todo_reader")
    try:
        if reader is not None:
            stored = reader()
        else:
            from core.claude_tools import ClaudeCodeTools

            stored = ClaudeCodeTools.todo_read().get("tasks")
    except Exception as exc:
        return unverified("todo_reread", f"the todo store could not be re-read: {exc}")
    if stored == todos:
        return verified("todo_reread", f"the todo store holds {len(todos)} item(s)",
                        observed={"items": len(todos)})
    return failed("todo_reread", "the todo store does not match what was written",
                  observed={"items": len(stored) if isinstance(stored, list) else None})


# ---------------------------------------------------------------------------
# Shell / code execution — the exit code is the evidence.  Dispatch used to
# drop it, so a failing command read exactly like a succeeding one.
# ---------------------------------------------------------------------------

def _verify_command(ctx: VerificationContext) -> VerificationResult:
    text = ctx.result_text
    m = re.search(r"\[Process finished with exit code (-?\d+)\]", text)
    if m:
        code = int(m.group(1))
        if code == 0:
            return verified("exit_code", "the command exited with code 0",
                            observed={"exit_code": 0})
        return failed("exit_code", f"the command exited with code {code}",
                      observed={"exit_code": code})
    if "Traceback (most recent call last)" in text:
        return failed("exit_code", "the code raised an exception (traceback in output)")
    if ctx.tool in ("test_and_heal", "test_runner"):
        if re.search(r"\b\d+ passed\b", text) and not re.search(r"\b\d+ failed\b", text):
            return verified("exit_code", "the test run reported passes and no failures")
        if re.search(r"\b\d+ failed\b|FAILED ", text):
            return failed("exit_code", "the test run reported failures")
    if isinstance(ctx.result, dict) and "exit_code" in ctx.result:
        code = ctx.result.get("exit_code")
        if code == 0:
            return verified("exit_code", "the command exited with code 0",
                            observed={"exit_code": 0})
        return failed("exit_code", f"the command exited with code {code}",
                      observed={"exit_code": code})
    return unverified("exit_code",
                      "no exit code was reported, so completion cannot be confirmed")


# ---------------------------------------------------------------------------
# Messaging — GUI keystroke sends have no read-back; provider URLs / SMTP
# acceptance / device acknowledgements do.
# ---------------------------------------------------------------------------

_MEDIA_URL = re.compile(r"https://www\.instagram\.com/(?:p|reel)/([\w-]+)/?")


def _verify_send_message(ctx: VerificationContext) -> VerificationResult:
    text = ctx.result_text
    platform = str(ctx.args.get("platform") or "whatsapp").lower()
    mode = str(ctx.args.get("mode") or "dm").lower()
    if mode == "upload" or "instagram" in platform:
        m = _MEDIA_URL.search(text)
        if m:
            return verified("provider_url",
                            "Instagram returned a published media URL",
                            observed={"media_code": m.group(1)})
        if "published: None" in text or "published:" in text:
            return unverified("provider_url",
                              "Instagram did not return a media URL to confirm publication")
    if platform in ("email", "mail") or "gmail" in platform or "outlook" in platform:
        if "successfully sent" in text.lower():
            return verified("smtp_acceptance",
                            "the mail server accepted the message for delivery")
        return unverified("smtp_acceptance",
                          "no mail-server acceptance was reported")
    return unverified(
        "gui_input",
        f"the message was typed into {platform} with keyboard automation; "
        "there is no read-back to confirm it sent",
    )


def _verify_instagram_post(ctx: VerificationContext) -> VerificationResult:
    m = _MEDIA_URL.search(ctx.result_text)
    if m:
        return verified("provider_url", "Instagram returned a published media URL",
                        observed={"media_code": m.group(1)})
    return unverified("provider_url",
                      "Instagram did not return a media URL to confirm publication")


def _verify_instagram_dm(ctx: VerificationContext) -> VerificationResult:
    return unverified(
        "gui_input",
        "the DM was sent through browser/API automation with no read-back "
        "of the thread to confirm delivery",
    )


# ---------------------------------------------------------------------------
# Helios-Ai Connect (paired devices) — the gateway result is the device's
# own acknowledgement, parsed instead of being read as an opaque string.
# ---------------------------------------------------------------------------

def _parse_json_result(result: Any) -> Optional[dict[str, Any]]:
    if isinstance(result, dict):
        return result
    if isinstance(result, str) and result.strip().startswith("{"):
        try:
            parsed = json.loads(result)
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _verify_connect(ctx: VerificationContext) -> Optional[VerificationResult]:
    if ctx.tool in ("connect_list_devices", "connect_get_device",
                    "connect_get_capabilities"):
        return not_applicable()
    data = _parse_json_result(ctx.result)
    if data is None:
        return unverified("device_acknowledgement",
                          "the gateway did not return a structured acknowledgement")
    if data.get("success") is False:
        return failed("device_acknowledgement",
                      str(data.get("error") or "the device reported failure"))
    if ctx.tool == "connect_execute":
        if data.get("success") is True:
            return verified("device_acknowledgement",
                            "the paired device acknowledged the command",
                            observed={"action": data.get("action"),
                                      "device": data.get("device")})
        return unverified("device_acknowledgement",
                          "the device acknowledgement did not confirm success")
    if ctx.tool == "connect_pair_device":
        pairing = data.get("pairing") or {}
        if pairing.get("pairing_code") or pairing.get("offer_id") or data.get("success"):
            return verified("gateway_state",
                            "a pairing offer was created (the device is not paired yet)",
                            observed={"offer_created": True})
        return unverified("gateway_state", "no pairing offer was returned")
    if ctx.tool == "connect_disconnect_device":
        if data.get("disconnected"):
            return verified("gateway_state", "the gateway closed the device connection",
                            observed={"disconnected": True})
        if data.get("success"):
            return unverified("gateway_state",
                              "the device was marked offline but no live "
                              "connection was closed to confirm disconnect")
    return None


# ---------------------------------------------------------------------------
# Google Workspace (Gmail SMTP / local calendar store / local drive store)
# ---------------------------------------------------------------------------

def _verify_google_workspace(ctx: VerificationContext) -> Optional[VerificationResult]:
    if is_read_only(ctx.tool, ctx.args):
        return not_applicable()
    service = str(ctx.args.get("service") or "").strip().lower()
    action = re.sub(r"^(workspace_|gmail_|calendar_|drive_)", "", _action_of(ctx.args))
    if not service:
        service = ("gmail" if any(w in action for w in ("gmail", "email", "mail"))
                   else "calendar" if any(w in action for w in ("calendar", "event", "schedule"))
                   else "drive" if any(w in action for w in ("drive", "file"))
                   else "gmail")
    if service == "gmail" and action in ("send", "compose", "draft"):
        if "successfully sent" in ctx.result_text.lower():
            return verified("smtp_acceptance",
                            "the mail server accepted the message for delivery")
        return unverified("smtp_acceptance", "no mail-server acceptance was reported")
    if service == "calendar":
        # Backed by the same local store as calendar_scheduler.
        mapped = dict(ctx.args)
        mapped["action"] = {"create": "add", "schedule": "add"}.get(action, action)
        sub = VerificationContext(tool="calendar_scheduler", args=mapped,
                                  result=ctx.result, pre=ctx.pre,
                                  hooks=ctx.hooks, sleeper=ctx.sleeper)
        return _verify_calendar(sub)
    if service == "drive" and action in ("upload", "save"):
        name = Path(str(ctx.args.get("path") or "")).name
        if name and "uploaded" in ctx.result_text.lower():
            return unverified("artifact_reread",
                              "the upload target is the local workspace store; "
                              "no stored path was reported to re-read")
        return unverified("artifact_reread", "no stored file path was reported")
    return None


# ---------------------------------------------------------------------------
# Smart home fallback (the service normally hands over its own evidence via
# set_pending_verification; this covers paths that do not).
# ---------------------------------------------------------------------------

def _verify_smart_home(ctx: VerificationContext) -> VerificationResult:
    return unverified(
        "device_state_reread",
        "the smart-home service did not report a re-read device state",
    )


def _verify_local_model(ctx: VerificationContext) -> Optional[VerificationResult]:
    action = _action_of(ctx.args) or "status"
    if action == "status":
        return not_applicable()
    if action == "pull":
        return unverified("background_started",
                          "the model download was started in the background; "
                          "completion has not been confirmed")
    brain = ctx.hooks.get("local_brain")
    if brain is None:
        try:
            from core.local_brain import local_brain as brain
        except Exception:
            brain = None
    if brain is None:
        return unverified("state_reread", "the local brain state could not be re-read")
    if action == "toggle_offline":
        return verified("state_reread",
                        f"offline mode now reads {'on' if brain.enabled else 'off'}",
                        observed={"local_mode_enabled": bool(brain.enabled)})
    if action == "set_active":
        target = str(ctx.args.get("model_name") or "")
        if target and brain.default_model == target:
            return verified("state_reread", f"active model now reads {target}",
                            expected={"model": target},
                            observed={"model": brain.default_model})
        return failed("state_reread",
                      f"active model reads {brain.default_model}, not {target}",
                      expected={"model": target},
                      observed={"model": brain.default_model})
    return None


def _verify_skill_install(ctx: VerificationContext) -> VerificationResult:
    text = ctx.result_text
    paths = _paths_in_result(text)
    # install_skill reports its path inside a dict repr; pull it out loosely.
    m = re.search(r"'path':\s*'([^']+SKILL\.md)'", text)
    if m:
        paths.append(Path(m.group(1)))
    for path in paths:
        if path.is_file() and path.stat().st_size > 0:
            return verified("file_reread", f"{path.parent.name}/SKILL.md exists on disk",
                            observed={"exists": True, "size": path.stat().st_size})
    if paths:
        return failed("file_reread", "the installed skill file does not exist",
                      expected={"path": str(paths[0])}, observed={"exists": False})
    return unverified("file_reread", "no installed skill path was reported to check")


def _gui_unverified(reason: str) -> Verifier:
    def _check(ctx: VerificationContext) -> VerificationResult:
        if is_read_only(ctx.tool, ctx.args):
            return not_applicable()
        if ctx.tool == "computer_control" and _action_of(ctx.args) == "screenshot":
            return _verify_artifact(ctx)
        return unverified("gui_input", reason)

    return _check


def _background_unverified(reason: str) -> Verifier:
    def _check(ctx: VerificationContext) -> VerificationResult:
        if is_read_only(ctx.tool, ctx.args):
            return not_applicable()
        return unverified("background_started", reason)

    return _check


# ---------------------------------------------------------------------------
# Registry assembly + public API
# ---------------------------------------------------------------------------

def _build_default_registry() -> VerifierRegistry:
    reg = VerifierRegistry()
    reg.register("file_write", _verify_file_write, capture=_capture_candidates)
    reg.register("file_edit", _verify_file_edit, capture=_capture_candidates)
    reg.register("file_controller", _verify_file_controller,
                 capture=_capture_file_controller)
    reg.register(
        ("presentation_builder", "spreadsheet_builder", "word_document",
         "pdf_document", "generate_image", "create_image", "text_to_image",
         "draw_image", "ai_art", "image_gen"),
        _verify_artifact, capture=_capture_artifact,
    )
    reg.register("open_app", _verify_open_app, capture=_capture_open_app)
    reg.register(("system_manager", "kill_process", "system_diagnostics",
                  "diagnostics", "hardware_control", "brightness_control"),
                 _verify_kill, capture=_capture_settings)
    reg.register(("computer_settings", "brightness"), _verify_computer_settings,
                 capture=_capture_settings)
    reg.register(("calendar_scheduler", "calendar", "schedule"),
                 _verify_calendar, capture=_capture_calendar)
    reg.register("reminder", _verify_reminder)
    reg.register("save_memory", _verify_save_memory)
    reg.register("undo", _verify_undo, capture=_capture_undo)
    reg.register("todo_write", _verify_todo_write)
    reg.register(("bash", "python_repl", "git_manager", "test_and_heal",
                  "test_runner"), _verify_command)
    reg.register("send_message", _verify_send_message)
    reg.register(("instagram_post_photo", "instagram_post_reel",
                  "upload_video", "video_publisher", "publish_video"),
                 _verify_instagram_post)
    reg.register(("instagram_send_dm", "instagram_reply"), _verify_instagram_dm)
    reg.register(("connect_execute", "connect_pair_device",
                  "connect_disconnect_device", "connect_list_devices",
                  "connect_get_device", "connect_get_capabilities"),
                 _verify_connect)
    reg.register(("google_workspace", "gmail", "google_calendar",
                  "google_drive", "workspace"), _verify_google_workspace,
                 capture=_capture_calendar)
    reg.register("smart_home_control", _verify_smart_home)
    reg.register("manage_local_model", _verify_local_model)
    reg.register("skill_install", _verify_skill_install)
    # GUI input / browser automation: no readable state to confirm against.
    reg.register(
        ("browser_control", "computer_control", "desktop_control",
         "smart_organizer", "desktop_organizer", "youtube_video",
         "open_embedded_browser", "spotify_controller", "spotify", "music",
         "call_screening", "execute_protocol", "circuit_assembler",
         "game_updater", "shutdown_helios_ai"),
        _gui_unverified(
            "this action drives the GUI or a browser and exposes no state "
            "that can be re-read to confirm it worked"
        ),
    )
    reg.register(
        ("dev_agent", "agent_task", "subagent_task", "dynamic_skill",
         "skill_forge", "auto_heal", "self_patch", "rollback"),
        _background_unverified(
            "this delegates to another agent or background worker; its "
            "report is not an independent confirmation"
        ),
    )
    reg.register("file_processor", _verify_artifact, capture=_capture_artifact)
    return reg


DEFAULT_REGISTRY = _build_default_registry()


def register_verifier(names, verifier, capture=None, *, replace=False) -> None:
    """Register a verifier for a tool name (or names) on the default registry."""
    DEFAULT_REGISTRY.register(names, verifier, capture=capture, replace=replace)


def capture_pre_state(tool: str, args: dict[str, Any] | None,
                      hooks: dict[str, Any] | None = None,
                      registry: VerifierRegistry | None = None) -> Any:
    """Snapshot pre-action state for ``tool``; never raises, never blocks."""
    # A stale pending verdict from an earlier call must not leak into this one.
    set_pending_verification(None)
    return (registry or DEFAULT_REGISTRY).capture(tool, dict(args or {}), hooks or {})


def verify_tool_result(tool: str, args: dict[str, Any] | None, result: Any,
                       pre: Any = None, hooks: dict[str, Any] | None = None,
                       sleeper: Callable[[float], None] = time.sleep,
                       registry: VerifierRegistry | None = None) -> VerificationResult:
    """Verify one completed tool call.  Never raises."""
    ctx = VerificationContext(tool=str(tool or ""), args=dict(args or {}),
                              result=result, pre=pre, hooks=hooks or {},
                              sleeper=sleeper)
    try:
        return (registry or DEFAULT_REGISTRY).verify(ctx)
    except Exception as exc:  # last-resort guard; verify() already guards
        return unverified("verifier_error", f"verification check failed to run: {exc}")


def annotate_result(result: Any, verification: VerificationResult) -> Any:
    """Attach the verdict to a tool result without breaking its shape.

    - dict results gain a ``_verification`` key;
    - JSON-string results gain a ``verification`` key and stay parseable;
    - plain-text results gain a bracketed note (skipped for read-only
      tools, where it would be noise on every lookup);
    - anything else is returned unchanged.
    """
    payload = verification.to_dict()
    if isinstance(result, dict):
        annotated = dict(result)
        annotated["_verification"] = payload
        return annotated
    if isinstance(result, str):
        parsed = _parse_json_result(result)
        if parsed is not None:
            parsed = dict(parsed)
            parsed["verification"] = payload
            return json.dumps(parsed, ensure_ascii=False)
        if verification.status == NOT_APPLICABLE:
            return result
        note = verification.note()
        if note in result:
            return result
        return f"{result}\n{note}" if result.strip() else note
    return result
