"""Step loop: snapshot -> plan -> validate -> (approve) -> execute -> repeat.

Hard bounds: max steps, wall-clock timeout, cooperative cancellation, and a
consecutive-error cap so a stuck/injected planner cannot spin forever.
Validation, approval-denial and execution errors are fed back to the planner
as history (so it can recover once or twice), never silently swallowed.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .browser import BrowserSession
from .planner import Planner
from .browser_policy import ApprovalDenied
from .schema import ActionValidationError, validate_action


@dataclass
class StepRecord:
    step: int
    action: dict[str, Any]
    result: dict[str, Any]


@dataclass
class AgentResult:
    status: str  # done | failed | max_steps | timeout | cancelled
    summary: str
    steps: list[StepRecord] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "done"


class BrowserAgent:
    def __init__(
        self,
        planner: Planner,
        session: BrowserSession,
        *,
        max_steps: int = 25,
        timeout_s: float = 300.0,
        max_consecutive_errors: int = 3,
        cancel_event: threading.Event | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_step: Callable[[StepRecord], None] | None = None,
    ):
        if max_steps < 1:
            raise ValueError("max_steps must be >= 1")
        if timeout_s <= 0:
            raise ValueError("timeout_s must be > 0")
        self.planner = planner
        self.session = session
        self.max_steps = max_steps
        self.timeout_s = timeout_s
        self.max_consecutive_errors = max_consecutive_errors
        self.cancel_event = cancel_event or threading.Event()
        self.clock = clock
        self.on_step = on_step

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self, task: str, start_url: str | None = None) -> AgentResult:
        if not task or not task.strip():
            return AgentResult("failed", "empty task")
        deadline = self.clock() + self.timeout_s
        history: list[dict[str, Any]] = []
        steps: list[StepRecord] = []
        consecutive_errors = 0

        def record(action: dict[str, Any], result: dict[str, Any]) -> StepRecord:
            rec = StepRecord(step=len(steps) + 1, action=action, result=result)
            steps.append(rec)
            history.append({"action": action, "result": result})
            if self.on_step:
                self.on_step(rec)
            return rec

        if start_url:
            try:
                action = validate_action(
                    {"action": "navigate", "url": start_url},
                    allow_private_hosts=self.session.config.allow_private_hosts)
                record(action.to_dict(), self.session.execute(action))
            except Exception as exc:
                return AgentResult("failed", f"start_url navigation failed: {exc}", steps)

        for _ in range(self.max_steps):
            if self.cancel_event.is_set():
                return AgentResult("cancelled", "cancelled by request", steps)
            if self.clock() >= deadline:
                return AgentResult("timeout", f"exceeded {self.timeout_s}s budget", steps)

            try:
                snapshot = self.session.snapshot()
                raw = self.planner.plan(task, snapshot, history)
            except Exception as exc:
                consecutive_errors += 1
                record({"action": "plan"}, {"ok": False, "error": f"planner/snapshot: {exc}"})
                if consecutive_errors >= self.max_consecutive_errors:
                    return AgentResult("failed", f"planner failed repeatedly: {exc}", steps)
                continue

            if self.cancel_event.is_set():
                return AgentResult("cancelled", "cancelled by request", steps)
            if self.clock() >= deadline:
                return AgentResult("timeout", f"exceeded {self.timeout_s}s budget", steps)

            try:
                action = validate_action(
                    raw, allow_private_hosts=self.session.config.allow_private_hosts)
            except ActionValidationError as exc:
                consecutive_errors += 1
                record(raw if isinstance(raw, dict) else {"raw": str(raw)},
                       {"ok": False, "error": f"invalid action rejected: {exc}"})
                if consecutive_errors >= self.max_consecutive_errors:
                    return AgentResult(
                        "failed", f"planner emitted invalid actions repeatedly: {exc}", steps)
                continue

            if action.name == "done":
                record(action.to_dict(), {"ok": True})
                return AgentResult("done", str(action.params["summary"]), steps)
            if action.name == "fail":
                record(action.to_dict(), {"ok": False})
                return AgentResult("failed", str(action.params["reason"]), steps)

            try:
                result = self.session.execute(action)
            except ApprovalDenied as exc:
                consecutive_errors += 1
                record(action.to_dict(),
                       {"ok": False, "error": f"approval denied: {exc.request.category}"})
                if consecutive_errors >= self.max_consecutive_errors:
                    return AgentResult(
                        "failed", "gated action(s) denied by approval gate", steps)
                continue
            except Exception as exc:
                consecutive_errors += 1
                record(action.to_dict(), {"ok": False, "error": str(exc)})
                if consecutive_errors >= self.max_consecutive_errors:
                    return AgentResult("failed", f"actions failed repeatedly: {exc}", steps)
                continue

            consecutive_errors = 0
            record(action.to_dict(), result)

        return AgentResult("max_steps", f"reached max_steps={self.max_steps}", steps)
