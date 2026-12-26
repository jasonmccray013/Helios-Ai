"""agent_pc/runtime.py — registration + execution wiring for Phase 1.

This is the call site the Phase 1 workstreams deliberately left open:
it constructs the browser session, approval gate, policy engine, audit
log and workspace, registers the session with the dashboard live view
(``dashboard.agent_pc_liveview.set_agent_pc_session``), and runs one
task at a time on a worker thread.

Control semantics (real halting, not just a state label):
  * pause / takeover — the planner wrapper blocks before planning the
    next step, so no further browser action is taken until resume.
    An action already executing when pause lands finishes that one
    action; nothing new starts.
  * stop — sets the agent cancel event and unblocks every wait
    (pause gate, approval wait). Pending approvals resolve as denied.
  * approvals — gated actions create a persistent ApprovalQueue record
    AND a live-view approval; whichever surface decides first
    (dashboard buttons, or the HUD confirm banner when bound) wins,
    the other is synced. Timeout / stop / no decision = deny, and the
    queue record is consumed (single-use) before execution proceeds.

Nothing here weakens existing gates: domain policy + rate limits come
from PolicyEngine, element-classified approval categories come from
browser_policy, credential fields stay refused in browser.py, and page
content remains untrusted data for the planner.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .agent import AgentResult, BrowserAgent, StepRecord
from .approvals import ApprovalQueue
from .audit import AuditLog, redact_text
from .browser import AgentPCConfig, BrowserSession
from .browser_policy import ApprovalGate, ApprovalRequest, PolicyDecision
from .planner import make_default_planner
from .policy import PolicyEngine
from .workspace import AgentWorkspace, default_workspace_root

# browser_policy categories -> policy.APPROVAL_REQUIRED_ACTIONS names.
# ("account" alone is not in that set and would auto-approve in the
# queue; mapping it to account_change keeps it gated.)
_CATEGORY_TO_ACTION = {
    "submit": "submit",
    "send": "send",
    "purchase": "purchase",
    "delete": "delete",
    "account": "account_change",
}

_COMMAND_PATTERNS = (
    re.compile(r"^\s*(?:please\s+)?use your browser to\s+(.+)$", re.I | re.S),
    re.compile(r"^\s*(?:please\s+)?browse (?:the web )?to\s+(.+)$", re.I | re.S),
    re.compile(r"^\s*agent[ -]?pc\s*:\s*(.+)$", re.I | re.S),
    re.compile(r"^\s*(?:please\s+)?open your browser and\s+(.+)$", re.I | re.S),
)


def parse_browser_command(text: str) -> Optional[str]:
    """Extract an agent-PC task from an explicit command, else None.

    Deliberately narrow: only unambiguous "use your browser to ..."
    style phrasing routes here, so ordinary chat never silently starts
    a browser session.
    """
    for pattern in _COMMAND_PATTERNS:
        match = pattern.match(str(text or ""))
        if match:
            task = match.group(1).strip()
            return task or None
    return None


class _DomainPolicyAdapter:
    """Adapt PolicyEngine/DomainPolicy to BrowserDomainPolicy.check_url."""

    def __init__(self, engine: PolicyEngine):
        self._engine = engine

    def check_url(self, url: str) -> PolicyDecision:
        decision = self._engine.evaluate("navigate", url=url)
        return PolicyDecision(decision.allowed, decision.reason)


def _load_policy_engine(repo_root: Path) -> PolicyEngine:
    """config/agent_pc_policy.json if present, else example defaults."""
    for name in ("agent_pc_policy.json", "agent_pc_policy.example.json"):
        path = repo_root / "config" / name
        if path.is_file():
            try:
                return PolicyEngine.from_file(path)
            except Exception:
                break  # fall through to fail-closed defaults
    return PolicyEngine()


class AgentPcRuntime:
    """One supervised agent-PC session, registered with the live view."""

    def __init__(
        self,
        *,
        workspace_root: Optional[Path] = None,
        repo_root: Optional[Path] = None,
        planner_factory: Optional[Callable[[], Any]] = None,
        session_factory: Optional[Callable[..., Any]] = None,
        approval_timeout_s: float = 300.0,
        hud_confirm: Optional[Callable[..., Any]] = None,
        headless: bool = False,
    ):
        self.repo_root = Path(repo_root) if repo_root else Path(__file__).resolve().parent.parent
        self.workspace = AgentWorkspace(workspace_root or default_workspace_root())
        self.state_dir = self.workspace.root / ".agent_pc"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.policy = _load_policy_engine(self.repo_root)
        self.audit = AuditLog(self.state_dir / "audit.jsonl")
        self.approval_queue = ApprovalQueue(self.state_dir / "approvals.json")
        self.approval_timeout_s = float(approval_timeout_s)
        self._planner_factory = planner_factory or make_default_planner
        self._session_factory = session_factory
        self._hud_confirm = hud_confirm
        self._headless = headless

        from dashboard.agent_pc_liveview import InMemoryAgentPcSession

        self._live = InMemoryAgentPcSession()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._agent: Optional[BrowserAgent] = None
        self._browser: Optional[Any] = None
        self._result: Optional[AgentResult] = None
        self._stop = threading.Event()

    # -- live-view protocol (delegated, plus real halting) -------------
    def status(self) -> dict:
        return self._live.status()

    def screenshot(self):
        return self._live.screenshot()

    def steps(self, *, limit: int = 100, after: int = 0) -> list:
        return self._live.steps(limit=limit, after=after)

    def approvals(self) -> list:
        return self._live.approvals()

    def decide_approval(self, approval_id: str, decision: str, note: str = "") -> dict:
        return self._live.decide_approval(approval_id, decision, note)

    def workspace_files(self) -> list:
        files = []
        for item in self.workspace.list_artifacts():
            files.append({
                "name": item.get("path", ""),
                "kind": item.get("kind", "file"),
                "size_bytes": item.get("size"),
                "added_at": item.get("registered_at"),
            })
        return files

    def control(self, action: str) -> dict:
        status = self._live.control(action)  # validates transition
        if action == "stop":
            self._stop.set()
            if self._agent is not None:
                self._agent.cancel()
            self.audit.record("control", "stop", actor="user")
        else:
            self.audit.record("control", action, actor="user")
        return status

    # -- approval bridge -------------------------------------------------
    def _approver(self, request: ApprovalRequest) -> bool:
        """ApprovalGate approver: queue + live view (+ HUD), default deny."""
        action_name = _CATEGORY_TO_ACTION.get(request.category, "submit")
        record = self.approval_queue.create(
            action_name,
            url=request.url,
            summary=f"{request.category}: {request.reason}",
            detail={"element": request.element_text,
                    "action": request.action.to_dict()},
            timeout=self.approval_timeout_s,
        )
        summary = redact_text(
            f"{request.category}: {request.reason}"
            + (f" — {request.element_text!r}" if request.element_text else ""))
        try:
            live = self._live.request_approval(
                summary, kind=request.category,
                detail=redact_text(request.url or ""))
        except Exception:
            live = None
        self.audit.record(f"approval:{request.category}", "requested",
                          url=request.url, detail={"queue_id": record["id"]})

        if self._hud_confirm is not None and live is not None:
            # HUD banner is an additional surface for the same decision;
            # confirming there decides the live-view approval. Failure to
            # show it never approves anything.
            try:
                self._hud_confirm(
                    key=f"agent_pc:{live['id']}",
                    title=f"Agent PC: {request.category}",
                    detail=summary,
                    run=lambda: self._decide_live_quietly(live["id"], "approve"),
                )
            except Exception:
                pass

        deadline = time.monotonic() + self.approval_timeout_s
        approved = False
        while time.monotonic() < deadline:
            if self._stop.is_set():
                break
            queue_rec = self.approval_queue.get(record["id"]) or {}
            if queue_rec.get("status") in ("approved", "auto_approved"):
                approved = True
                break
            if queue_rec.get("status") in ("denied", "expired", "consumed"):
                break
            if live is not None:
                live_rec = next(
                    (a for a in self._live.approvals() if a["id"] == live["id"]),
                    None)
                if live_rec and live_rec["status"] != "pending":
                    approved = live_rec["status"] == "approved"
                    # Sync the persistent queue with the dashboard decision.
                    try:
                        if approved:
                            self.approval_queue.approve(record["id"], actor="dashboard")
                        else:
                            self.approval_queue.deny(record["id"], actor="dashboard")
                    except Exception:
                        pass
                    break
            time.sleep(0.2)

        if approved:
            # Single-use: one decision authorises exactly one execution.
            approved = self.approval_queue.consume(record["id"])
        else:
            try:
                self.approval_queue.deny(record["id"], actor="timeout-or-stop")
            except Exception:
                pass
            if live is not None:
                self._decide_live_quietly(live["id"], "reject")
        self.audit.record(f"approval:{request.category}",
                          "approved" if approved else "denied",
                          url=request.url, detail={"queue_id": record["id"]})
        return approved

    def _decide_live_quietly(self, approval_id: str, decision: str) -> str:
        try:
            self._live.decide_approval(approval_id, decision)
        except Exception:
            pass  # already decided elsewhere; one-shot semantics hold
        return ""

    # -- pause/takeover gate ---------------------------------------------
    def _wait_until_running(self) -> bool:
        """Block while paused/takeover. False means stop was requested."""
        while not self._stop.is_set():
            state = self._live.status()["state"]
            if state == "running":
                return True
            if state in ("stopped", "error", "not_running"):
                return False
            time.sleep(0.2)
        return False

    # -- task execution ----------------------------------------------------
    def run_task(self, task: str, start_url: Optional[str] = None,
                 *, max_steps: int = 25, timeout_s: float = 300.0) -> AgentResult:
        """Run one task synchronously (call from a worker thread)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive() \
                    and threading.current_thread() is not self._thread:
                return AgentResult("failed", "an agent-PC task is already running")
            self._stop = threading.Event()
            self._result = None

        from dashboard.agent_pc_liveview import set_agent_pc_session

        self._live.begin(task)
        set_agent_pc_session(self)
        self.audit.record("task", "started", detail={"task": redact_text(task)[:500]})
        try:
            gate = ApprovalGate(approver=self._approver)
            if self._session_factory is not None:
                browser = self._session_factory(
                    approval_gate=gate,
                    domain_policy=_DomainPolicyAdapter(self.policy))
            else:
                config = AgentPCConfig(
                    workspace_dir=self.workspace.root,
                    headless=self._headless,
                    allow_private_hosts=bool(
                        self.policy.domains.allow_private),
                    executable_path=os.environ.get(
                        "HELIOS_AGENT_PC_CHROMIUM") or None,
                )
                browser = BrowserSession(
                    config,
                    domain_policy=_DomainPolicyAdapter(self.policy),
                    approval_gate=gate,
                )
            self._browser = browser
            planner = self._planner_factory()
            runtime = self

            class _GatedPlanner:
                def plan(self, task_, snapshot, history):
                    if not runtime._wait_until_running():
                        raise RuntimeError("session stopped by user")
                    return planner.plan(task_, snapshot, history)

            agent = BrowserAgent(
                _GatedPlanner(), browser,
                max_steps=max_steps, timeout_s=timeout_s,
                on_step=self._on_step,
            )
            self._agent = agent
            if self._stop.is_set():
                agent.cancel()
            with browser:
                result = agent.run(task, start_url)
            self._result = result
            self.audit.record("task", result.status,
                              detail={"summary": redact_text(result.summary)[:500],
                                      "steps": len(result.steps)})
            self._live.finish(error="" if result.ok else result.summary)
            return result
        except Exception as exc:
            self.audit.record("task", "error", detail={"error": redact_text(str(exc))[:500]})
            try:
                self._live.finish(error=str(exc))
            except Exception:
                pass
            result = AgentResult("failed", f"agent-PC session failed: {exc}")
            self._result = result
            return result
        finally:
            self._agent = None
            self._browser = None

    def start_task_async(self, task: str, start_url: Optional[str] = None,
                         **kwargs: Any) -> threading.Thread:
        thread = threading.Thread(
            target=self.run_task, args=(task, start_url), kwargs=kwargs,
            name="agent-pc-task", daemon=True)
        with self._lock:
            self._thread = thread
        thread.start()
        return thread

    def _on_step(self, rec: StepRecord) -> None:
        action_name = str(rec.action.get("action", "step"))
        ok = bool(rec.result.get("ok", True)) if isinstance(rec.result, dict) else True
        text = redact_text(
            f"{action_name}: {'ok' if ok else rec.result.get('error', 'failed')}"
        )[:500]
        try:
            self._live.record_step(action_name, text)
        except Exception:
            pass
        self.audit.record(action_name, "ok" if ok else "failed",
                          url=str(rec.result.get("url", "")) if isinstance(rec.result, dict) else "")
        # Refresh the live-view frame when a real page is available.
        page = getattr(self._browser, "_page", None)
        if page is not None:
            try:
                frame = page.screenshot(type="png")
                if frame:
                    self._live.set_frame(frame, ref=f"step-{rec.step}")
            except Exception:
                pass


_RUNTIME: Optional[AgentPcRuntime] = None
_RUNTIME_LOCK = threading.Lock()


def get_runtime(**kwargs: Any) -> AgentPcRuntime:
    """Process-wide runtime singleton (one session at a time, Phase 1)."""
    global _RUNTIME
    with _RUNTIME_LOCK:
        if _RUNTIME is None:
            if "hud_confirm" not in kwargs:
                # Bind the HUD confirm banner when the UI has wired it;
                # headless runs simply have no HUD surface (dashboard
                # approvals still work, default remains deny).
                try:
                    from core import confirm as _confirm

                    if getattr(_confirm, "_show_cb", None) is not None:
                        kwargs["hud_confirm"] = _confirm.request
                except Exception:
                    pass
            _RUNTIME = AgentPcRuntime(**kwargs)
        return _RUNTIME


def run_agent_pc_task(task: str, start_url: Optional[str] = None) -> str:
    """Tool entry point: run a task, return an honest spoken summary."""
    task = str(task or "").strip()
    if not task:
        return "I need a task for the browser agent."
    runtime = get_runtime()
    if runtime.status()["state"] in ("running", "paused", "takeover"):
        return ("The agent browser is already busy with a task. "
                "You can watch, pause, or stop it in the dashboard live view.")
    result = runtime.run_task(task, start_url)
    if result.ok:
        return f"Browser task done: {result.summary}"
    return (f"Browser task {result.status}: {result.summary} "
            f"({len(result.steps)} step(s) taken; details in the live view.)")
