"""
dashboard/agent_pc_liveview.py — Agent-PC live view + control API (Phase 1).

This module is the dashboard/API slice of the Helios-Ai "agent computer":
it lets the owner watch an agent-PC session (latest screenshot frame, step
log, workspace artifacts), answer approval requests, and pause / resume /
take over / stop the session.

It deliberately does NOT drive a browser. The browser-core and workspace
workstreams own the real session; they plug in through the
``AgentPcSession`` protocol below and register their session with
``set_agent_pc_session()``. Until one does, every endpoint reports the
honest ``not_running`` state — no placeholder frames, steps, or approvals
are ever fabricated.

Adapter notes for the browser-core / workspace workstreams
----------------------------------------------------------
Implement ``AgentPcSession`` (or subclass/wrap ``InMemoryAgentPcSession``,
the reference implementation) and call ``set_agent_pc_session(session)``
when a session starts; call ``set_agent_pc_session(None)`` when it ends.

* ``status()`` must return the dict shape documented on the protocol.
  ``state`` is one of: not_running, running, paused, takeover, stopped,
  error. ``takeover`` means the human is driving and the agent must not
  act; ``resume`` hands control back to the agent.
* ``screenshot()`` returns the latest frame only (``Frame``), or ``None``
  when no frame exists yet. Frames larger than ``MAX_FRAME_BYTES`` are
  served by reference/metadata only, never as inline base64.
* ``decide_approval()`` must be one-shot: a decided approval can never be
  decided again. Raise ``ApprovalNotFound`` / ``ApprovalAlreadyDecided``.
* ``control(action)`` raises ``InvalidTransition`` for moves that do not
  make sense from the current state (e.g. pausing a stopped session).
  The real session must actually halt agent actions on pause/takeover/
  stop — flipping the state label alone is not a control.
* Never put credentials, tokens, or page secrets into step text, approval
  summaries, or artifact names. This API shows them to the dashboard.

Auth
----
Reuses the gateway admin token (``HELIOS_GATEWAY_ADMIN_TOKEN``), following
``helios_ai_connect/gateway/server.py`` exactly: fail closed with 503 when
no admin token is configured, 401 when the supplied token (``X-Admin-Token``
header or ``Authorization: Bearer ...``) does not match. When mounted on
the dashboard app, a valid dashboard session token is required *in
addition* (see ``create_agent_pc_router(dashboard_token_error=...)``), so
mounting here never weakens either existing auth scheme.
"""

from __future__ import annotations

import base64
import hmac
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol, runtime_checkable

try:  # FastAPI resolves the postponed ``Request`` annotations below from
    # module globals, so it must live here even though the router factory
    # imports the rest of FastAPI lazily (the session/reference code above
    # the router stays usable without FastAPI installed).
    from fastapi import Request
except Exception:  # pragma: no cover - dashboard deps not installed
    Request = Any  # type: ignore[assignment,misc]

# Inline base64 frames are bounded so a polling dashboard can never be
# handed an unbounded payload. Larger frames are reference-only.
MAX_FRAME_BYTES = 1_500_000
MAX_STEPS_KEPT = 500
MAX_STEP_TEXT = 500
MAX_NOTE_TEXT = 500

STATES = ("not_running", "running", "paused", "takeover", "stopped", "error")
CONTROL_ACTIONS = ("pause", "resume", "stop", "takeover")
DECISIONS = ("approve", "reject")

# Legal control transitions: action -> {from_state: to_state}.
# ``stop`` from ``stopped`` is idempotent (stopping twice is not an error);
# every other move not listed here is an InvalidTransition.
_TRANSITIONS: dict[str, dict[str, str]] = {
    "pause": {"running": "paused"},
    "resume": {"paused": "running", "takeover": "running"},
    "takeover": {"running": "takeover", "paused": "takeover"},
    "stop": {
        "running": "stopped",
        "paused": "stopped",
        "takeover": "stopped",
        "error": "stopped",
        "stopped": "stopped",
    },
}


class AgentPcError(Exception):
    """Base class; ``error_code`` is surfaced verbatim in API responses."""

    error_code = "AGENT_PC_ERROR"
    status_code = 400


class SessionNotRunning(AgentPcError):
    error_code = "SESSION_NOT_RUNNING"
    status_code = 409


class InvalidTransition(AgentPcError):
    error_code = "INVALID_TRANSITION"
    status_code = 409


class ApprovalNotFound(AgentPcError):
    error_code = "APPROVAL_NOT_FOUND"
    status_code = 404


class ApprovalAlreadyDecided(AgentPcError):
    error_code = "APPROVAL_ALREADY_DECIDED"
    status_code = 409


@dataclass
class Frame:
    """One screenshot frame. ``data`` may be None for reference-only frames."""

    ref: str
    mime_type: str = "image/png"
    data: Optional[bytes] = None
    width: Optional[int] = None
    height: Optional[int] = None
    captured_at: float = field(default_factory=time.time)

    @property
    def size_bytes(self) -> Optional[int]:
        return len(self.data) if self.data is not None else None

    def metadata(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "mime_type": self.mime_type,
            "width": self.width,
            "height": self.height,
            "captured_at": self.captured_at,
            "size_bytes": self.size_bytes,
            "inline_available": (
                self.data is not None and len(self.data) <= MAX_FRAME_BYTES
            ),
        }


@runtime_checkable
class AgentPcSession(Protocol):
    """Session-state interface the browser-core/workspace modules implement.

    ``status()`` returns at least::

        {"state": <one of STATES>, "running": bool,
         "session_id": str | None, "task": str | None,
         "started_at": float | None, "updated_at": float,
         "pending_approvals": int, "step_count": int,
         "detail": str | None}
    """

    def status(self) -> dict[str, Any]: ...

    def screenshot(self) -> Optional[Frame]: ...

    def steps(self, *, limit: int = 100, after: int = 0) -> list[dict[str, Any]]: ...

    def approvals(self) -> list[dict[str, Any]]: ...

    def decide_approval(
        self, approval_id: str, decision: str, note: str = ""
    ) -> dict[str, Any]: ...

    def control(self, action: str) -> dict[str, Any]: ...

    def workspace_files(self) -> list[dict[str, Any]]: ...


def _clip(text: Any, limit: int = MAX_STEP_TEXT) -> str:
    return str(text or "")[:limit]


class InMemoryAgentPcSession:
    """Reference ``AgentPcSession`` implementation (in-memory, thread-safe).

    A fresh instance is honestly ``not_running``. The owning workstream
    drives it (or wraps it) via ``begin`` / ``record_step`` / ``set_frame``
    / ``request_approval`` / ``add_artifact`` / ``finish``; the dashboard
    API only reads state and issues decide/control calls.
    """

    def __init__(self, *, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._state = "not_running"
        self._session_id: Optional[str] = None
        self._task: Optional[str] = None
        self._detail: Optional[str] = None
        self._started_at: Optional[float] = None
        self._updated_at = clock()
        self._frame: Optional[Frame] = None
        self._steps: list[dict[str, Any]] = []
        self._step_seq = 0
        self._approvals: dict[str, dict[str, Any]] = {}
        self._artifacts: list[dict[str, Any]] = []

    # ── producer side (browser-core / workspace adapter calls these) ─────

    def begin(self, task: str = "", *, session_id: Optional[str] = None) -> dict:
        with self._lock:
            if self._state in ("running", "paused", "takeover"):
                raise InvalidTransition(
                    f"Cannot begin: session already {self._state}."
                )
            now = self._clock()
            self._state = "running"
            self._session_id = session_id or uuid.uuid4().hex[:16]
            self._task = _clip(task) or None
            self._detail = None
            self._started_at = now
            self._updated_at = now
            self._frame = None
            self._steps = []
            self._step_seq = 0
            self._approvals = {}
            self._artifacts = []
            return self._status_locked()

    def finish(self, *, error: str = "") -> dict:
        with self._lock:
            if self._state == "not_running":
                raise SessionNotRunning("No agent-PC session is running.")
            self._state = "error" if error else "stopped"
            self._detail = _clip(error) or None
            self._updated_at = self._clock()
            return self._status_locked()

    def record_step(self, kind: str, text: str) -> dict:
        with self._lock:
            self._step_seq += 1
            step = {
                "seq": self._step_seq,
                "at": self._clock(),
                "kind": _clip(kind, 64) or "step",
                "text": _clip(text),
                "state": self._state,
            }
            self._steps.append(step)
            self._steps = self._steps[-MAX_STEPS_KEPT:]
            self._updated_at = step["at"]
            return dict(step)

    def set_frame(
        self,
        data: Optional[bytes],
        *,
        ref: str = "",
        mime_type: str = "image/png",
        width: Optional[int] = None,
        height: Optional[int] = None,
    ) -> Frame:
        with self._lock:
            frame = Frame(
                ref=ref or f"frame-{self._step_seq}-{int(self._clock() * 1000)}",
                mime_type=mime_type or "image/png",
                data=bytes(data) if data is not None else None,
                width=width,
                height=height,
                captured_at=self._clock(),
            )
            self._frame = frame
            self._updated_at = frame.captured_at
            return frame

    def request_approval(
        self, summary: str, *, kind: str = "action", detail: str = ""
    ) -> dict:
        with self._lock:
            if self._state in ("not_running", "stopped", "error"):
                raise SessionNotRunning(
                    f"Cannot request approval while session is {self._state}."
                )
            approval = {
                "id": uuid.uuid4().hex[:16],
                "kind": _clip(kind, 64) or "action",
                "summary": _clip(summary),
                "detail": _clip(detail),
                "status": "pending",
                "requested_at": self._clock(),
                "decided_at": None,
                "decision": None,
                "note": "",
            }
            self._approvals[approval["id"]] = approval
            self._updated_at = approval["requested_at"]
            return dict(approval)

    def add_artifact(
        self, name: str, *, kind: str = "file", size_bytes: Optional[int] = None
    ) -> dict:
        """Register a workspace artifact by *relative* name only.

        Absolute paths and ``..`` segments are rejected so the listing can
        never leak or traverse the host filesystem. This API lists
        artifacts; it does not serve their contents.
        """
        clean = str(name or "").strip().replace("\\", "/")
        if (
            not clean
            or clean.startswith("/")
            or ".." in clean.split("/")
            or ":" in clean.split("/")[0]
        ):
            raise AgentPcError(f"Artifact name must be a relative path: {name!r}")
        with self._lock:
            artifact = {
                "name": clean,
                "kind": _clip(kind, 64) or "file",
                "size_bytes": size_bytes,
                "added_at": self._clock(),
            }
            self._artifacts = [a for a in self._artifacts if a["name"] != clean]
            self._artifacts.append(artifact)
            return dict(artifact)

    # ── consumer side (the AgentPcSession protocol) ──────────────────────

    def _status_locked(self) -> dict[str, Any]:
        return {
            "state": self._state,
            "running": self._state in ("running", "paused", "takeover"),
            "session_id": self._session_id,
            "task": self._task,
            "detail": self._detail,
            "started_at": self._started_at,
            "updated_at": self._updated_at,
            "pending_approvals": sum(
                1 for a in self._approvals.values() if a["status"] == "pending"
            ),
            "step_count": self._step_seq,
            "has_frame": self._frame is not None,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def screenshot(self) -> Optional[Frame]:
        with self._lock:
            return self._frame

    def steps(self, *, limit: int = 100, after: int = 0) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 100), 200))
        with self._lock:
            return [dict(s) for s in self._steps if s["seq"] > after][-limit:]

    def approvals(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(a)
                for a in sorted(
                    self._approvals.values(), key=lambda a: a["requested_at"]
                )
            ]

    def decide_approval(
        self, approval_id: str, decision: str, note: str = ""
    ) -> dict[str, Any]:
        if decision not in DECISIONS:
            raise AgentPcError(
                f"Decision must be one of {DECISIONS}, got {decision!r}."
            )
        with self._lock:
            approval = self._approvals.get(str(approval_id or ""))
            if approval is None:
                raise ApprovalNotFound(f"No approval with id {approval_id!r}.")
            if approval["status"] != "pending":
                raise ApprovalAlreadyDecided(
                    f"Approval {approval_id!r} was already "
                    f"{approval['status']}."
                )
            approval["status"] = "approved" if decision == "approve" else "rejected"
            approval["decision"] = decision
            approval["note"] = _clip(note, MAX_NOTE_TEXT)
            approval["decided_at"] = self._clock()
            self._updated_at = approval["decided_at"]
            return dict(approval)

    def control(self, action: str) -> dict[str, Any]:
        if action not in CONTROL_ACTIONS:
            raise AgentPcError(
                f"Control action must be one of {CONTROL_ACTIONS}, "
                f"got {action!r}."
            )
        with self._lock:
            if self._state == "not_running":
                raise SessionNotRunning("No agent-PC session is running.")
            target = _TRANSITIONS[action].get(self._state)
            if target is None:
                raise InvalidTransition(
                    f"Cannot {action} a session that is {self._state}."
                )
            self._state = target
            self._updated_at = self._clock()
            return self._status_locked()

    def workspace_files(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(a) for a in self._artifacts]


class _NullSession:
    """Honest not-running stand-in used until a real session registers."""

    def status(self) -> dict[str, Any]:
        return {
            "state": "not_running",
            "running": False,
            "session_id": None,
            "task": None,
            "detail": "No agent-PC session has been started.",
            "started_at": None,
            "updated_at": time.time(),
            "pending_approvals": 0,
            "step_count": 0,
            "has_frame": False,
        }

    def screenshot(self) -> None:
        return None

    def steps(self, *, limit: int = 100, after: int = 0) -> list:
        return []

    def approvals(self) -> list:
        return []

    def decide_approval(self, approval_id: str, decision: str, note: str = ""):
        raise SessionNotRunning("No agent-PC session is running.")

    def control(self, action: str):
        if action not in CONTROL_ACTIONS:
            raise AgentPcError(
                f"Control action must be one of {CONTROL_ACTIONS}, "
                f"got {action!r}."
            )
        raise SessionNotRunning("No agent-PC session is running.")

    def workspace_files(self) -> list:
        return []


_NULL_SESSION = _NullSession()
_registered_session: Optional[AgentPcSession] = None
_registry_lock = threading.Lock()


def set_agent_pc_session(session: Optional[AgentPcSession]) -> None:
    """Register (or clear, with ``None``) the live agent-PC session."""
    global _registered_session
    with _registry_lock:
        _registered_session = session


def get_agent_pc_session() -> AgentPcSession:
    with _registry_lock:
        return _registered_session or _NULL_SESSION  # type: ignore[return-value]


def _admin_token_from_env() -> str:
    return str(os.environ.get("HELIOS_GATEWAY_ADMIN_TOKEN") or "")


def create_agent_pc_router(
    *,
    session_provider: Callable[[], AgentPcSession] = get_agent_pc_session,
    admin_token_provider: Callable[[], str] = _admin_token_from_env,
    dashboard_token_error: Optional[Callable[[str], str]] = None,
    page_html_provider: Optional[Callable[[], str]] = None,
):
    """Build the FastAPI router for ``/api/agent-pc/*`` (+ ``/agent-pc`` page).

    ``dashboard_token_error``: when mounting on the dashboard app, pass
    ``DashboardServer._token_error`` so a valid dashboard session token is
    required in addition to the admin token. The dashboard bearer token is
    read from ``X-Dashboard-Token`` (preferred, so ``Authorization`` stays
    free for the admin token) or ``Authorization: Bearer ...`` when the
    admin token arrives via ``X-Admin-Token``.
    """
    from fastapi import APIRouter, Depends, HTTPException, Request
    from fastapi.responses import HTMLResponse, JSONResponse

    async def require_admin(request: Request) -> None:
        # Same fail-closed semantics as the gateway admin dependency.
        expected = str(admin_token_provider() or "")
        if not expected:
            raise HTTPException(
                status_code=503,
                detail="Gateway admin token is not configured.",
            )
        supplied = request.headers.get("x-admin-token") or ""
        auth = request.headers.get("authorization") or ""
        bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not supplied:
            supplied = bearer
        if not supplied or not hmac.compare_digest(supplied, expected):
            raise HTTPException(
                status_code=401, detail="Admin authentication required."
            )
        if dashboard_token_error is not None:
            dash = request.headers.get("x-dashboard-token") or ""
            if not dash and bearer and bearer != supplied:
                dash = bearer
            if not dash and supplied == bearer:
                # Admin token came via Authorization; no dashboard token
                # was presented separately.
                dash = ""
            code = dashboard_token_error(dash)
            if code:
                raise HTTPException(
                    status_code=401,
                    detail=f"Dashboard session required ({code}).",
                )

    router = APIRouter(dependencies=[Depends(require_admin)])

    def _error(exc: AgentPcError) -> JSONResponse:
        return JSONResponse(
            {"ok": False, "error": str(exc), "error_code": exc.error_code},
            status_code=exc.status_code,
        )

    @router.get("/api/agent-pc/status")
    async def agent_pc_status():
        return {"ok": True, **session_provider().status()}

    @router.get("/api/agent-pc/screenshot")
    async def agent_pc_screenshot(format: str = "ref"):
        session = session_provider()
        status = session.status()
        frame = session.screenshot()
        if frame is None:
            # Honest empty state: polling clients get a clear not-running /
            # no-frame-yet answer, never a fabricated image.
            return {
                "ok": True,
                "running": status["running"],
                "state": status["state"],
                "frame": None,
            }
        payload: dict[str, Any] = {
            "ok": True,
            "running": status["running"],
            "state": status["state"],
            "frame": frame.metadata(),
        }
        if format == "base64":
            if frame.data is None or len(frame.data) > MAX_FRAME_BYTES:
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "Frame is reference-only (missing or over "
                        f"the {MAX_FRAME_BYTES}-byte inline limit).",
                        "error_code": "FRAME_TOO_LARGE_FOR_INLINE",
                        "frame": frame.metadata(),
                    },
                    status_code=413,
                )
            payload["frame"]["data_base64"] = base64.b64encode(
                frame.data
            ).decode("ascii")
        elif format != "ref":
            return JSONResponse(
                {
                    "ok": False,
                    "error": "format must be 'ref' or 'base64'.",
                    "error_code": "INVALID_FORMAT",
                },
                status_code=400,
            )
        return payload

    @router.get("/api/agent-pc/steps")
    async def agent_pc_steps(limit: int = 100, after: int = 0):
        session = session_provider()
        status = session.status()
        return {
            "ok": True,
            "running": status["running"],
            "state": status["state"],
            "steps": session.steps(limit=limit, after=after),
        }

    @router.get("/api/agent-pc/approvals")
    async def agent_pc_approvals():
        session = session_provider()
        status = session.status()
        return {
            "ok": True,
            "running": status["running"],
            "state": status["state"],
            "approvals": session.approvals(),
        }

    @router.post("/api/agent-pc/approvals/{approval_id}/decide")
    async def agent_pc_decide(approval_id: str, request: Request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        try:
            approval = session_provider().decide_approval(
                approval_id,
                str(body.get("decision") or ""),
                str(body.get("note") or ""),
            )
        except AgentPcError as exc:
            return _error(exc)
        return {"ok": True, "approval": approval}

    async def _do_control(action: str):
        try:
            status = session_provider().control(action)
        except AgentPcError as exc:
            return _error(exc)
        return {"ok": True, **status}

    @router.post("/api/agent-pc/control/{action}")
    async def agent_pc_control(action: str):
        return await _do_control(action)

    @router.post("/api/agent-pc/control")
    async def agent_pc_control_body(request: Request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = str((body or {}).get("action") or "") if isinstance(body, dict) else ""
        return await _do_control(action)

    @router.get("/api/agent-pc/workspace/files")
    @router.get("/api/agent-pc/artifacts")
    async def agent_pc_files():
        session = session_provider()
        status = session.status()
        return {
            "ok": True,
            "running": status["running"],
            "state": status["state"],
            "files": session.workspace_files(),
        }

    if page_html_provider is not None:
        # Page shell only, like the dashboard index: it carries no data and
        # no token; every API call it makes is admin(+dashboard) gated.
        page_router = APIRouter()

        @page_router.get("/agent-pc", response_class=HTMLResponse)
        async def agent_pc_page():
            return HTMLResponse(page_html_provider())

        return _CombinedRouter(router, page_router)

    return router


class _CombinedRouter:
    """Lets ``app.include_router(create_agent_pc_router(...))`` mount both
    the gated API router and the ungated page shell in one call."""

    def __init__(self, api_router: Any, page_router: Any):
        self._routers = (api_router, page_router)

    def include_into(self, app: Any) -> None:
        for r in self._routers:
            app.include_router(r)


def mount_agent_pc(app: Any, **kwargs: Any) -> None:
    """Mount the agent-PC API (and page, if provided) on a FastAPI app."""
    built = create_agent_pc_router(**kwargs)
    if isinstance(built, _CombinedRouter):
        built.include_into(app)
    else:
        app.include_router(built)
