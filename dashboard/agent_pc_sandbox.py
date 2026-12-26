"""dashboard/agent_pc_sandbox.py — Phase 2 sandbox live view API.

Routes (same auth as Phase 1: gateway admin token AND dashboard
session, fail-closed when the admin token is unconfigured):

  GET  /api/agent-pc/sandbox/status     backend/isolation/limits/network
  GET  /api/agent-pc/sandbox/terminal   bounded terminal log
  GET  /api/agent-pc/sandbox/snapshots  snapshot list
  POST /api/agent-pc/sandbox/control/{start|stop|kill}
  POST /api/agent-pc/sandbox/snapshot   {label?}
  POST /api/agent-pc/sandbox/rollback   {snapshot_id}
  POST /api/agent-pc/sandbox/exec       {command} — human-typed in the
       dashboard, so the human IS the approver for write/install/
       destructive tiers; denied-tier commands still never run.

The manager is injectable for tests; production uses
agent_pc.sandbox.get_sandbox_manager().
"""
from __future__ import annotations

import hmac
import os
from typing import Any, Callable, Optional

try:
    from fastapi import Request
except Exception:  # FastAPI absent: router factory will fail on import there
    Request = Any  # type: ignore


def _admin_token_from_env() -> str:
    return str(os.environ.get("HELIOS_GATEWAY_ADMIN_TOKEN") or "")


def create_sandbox_router(
    *,
    manager_provider: Optional[Callable[[], Any]] = None,
    admin_token_provider: Callable[[], str] = _admin_token_from_env,
    dashboard_token_error: Optional[Callable[[str], str]] = None,
):
    from fastapi import APIRouter, Depends, HTTPException, Request
    from fastapi.responses import JSONResponse

    if manager_provider is None:
        from agent_pc.sandbox import get_sandbox_manager
        manager_provider = get_sandbox_manager

    async def require_admin(request: Request) -> None:
        expected = str(admin_token_provider() or "")
        if not expected:
            raise HTTPException(status_code=503,
                                detail="Gateway admin token is not configured.")
        supplied = request.headers.get("x-admin-token") or ""
        auth = request.headers.get("authorization") or ""
        bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not supplied:
            supplied = bearer
        if not supplied or not hmac.compare_digest(supplied, expected):
            raise HTTPException(status_code=401,
                                detail="Admin authentication required.")
        if dashboard_token_error is not None:
            dash = request.headers.get("x-dashboard-token") or ""
            if not dash and bearer and bearer != supplied:
                dash = bearer
            code = dashboard_token_error(dash)
            if code:
                raise HTTPException(
                    status_code=401,
                    detail=f"Dashboard session required ({code}).")

    router = APIRouter(dependencies=[Depends(require_admin)])

    def _err(exc: Exception, code: int = 400) -> JSONResponse:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=code)

    @router.get("/api/agent-pc/sandbox/status")
    async def sandbox_status():
        manager = manager_provider()
        return {"ok": True, **manager.status(),
                "detection": manager.detect()}

    @router.get("/api/agent-pc/sandbox/terminal")
    async def sandbox_terminal(limit: int = 100):
        return {"ok": True, "entries": manager_provider().terminal_log(limit=limit)}

    @router.get("/api/agent-pc/sandbox/snapshots")
    async def sandbox_snapshots():
        return {"ok": True, "snapshots": manager_provider().list_snapshots()}

    @router.post("/api/agent-pc/sandbox/control/{action}")
    async def sandbox_control(action: str):
        manager = manager_provider()
        try:
            if action == "start":
                return {"ok": True, **manager.start()}
            if action == "stop":
                return {"ok": True, **manager.stop()}
            if action == "kill":
                return {"ok": True, **manager.stop(kill=True)}
            return _err(ValueError(f"unknown control {action!r}"), 404)
        except Exception as exc:
            return _err(exc, 409)

    @router.post("/api/agent-pc/sandbox/snapshot")
    async def sandbox_snapshot(request: Request):
        body = await _body(request)
        try:
            return {"ok": True, "snapshot": manager_provider().snapshot(
                str(body.get("label") or ""))}
        except Exception as exc:
            return _err(exc, 409)

    @router.post("/api/agent-pc/sandbox/rollback")
    async def sandbox_rollback(request: Request):
        body = await _body(request)
        snap_id = str(body.get("snapshot_id") or "")
        if not snap_id:
            return _err(ValueError("snapshot_id required"))
        try:
            return {"ok": True, **manager_provider().rollback(snap_id)}
        except Exception as exc:
            return _err(exc, 409)

    @router.post("/api/agent-pc/sandbox/exec")
    async def sandbox_exec(request: Request):
        body = await _body(request)
        command = str(body.get("command") or "").strip()
        if not command:
            return _err(ValueError("command required"))
        try:
            # Dashboard exec is typed by the authenticated human: that
            # is the approval for gated tiers. Denied tier still refuses.
            result = manager_provider().exec(command, approved=True, actor="user")
            return {"ok": True, "result": result.to_dict()}
        except Exception as exc:
            return _err(exc, 403)

    return router


async def _body(request) -> dict:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def mount_sandbox(app: Any, **kwargs: Any) -> None:
    app.include_router(create_sandbox_router(**kwargs))
