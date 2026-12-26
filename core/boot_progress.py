"""core/boot_progress.py -- real startup progress, not a simulation.

The boot overlay used to run a fixed 3.6s animation while its
``add_step`` / ``set_step_status`` / ``set_progress`` methods were no-ops,
and ``main.py`` reported hard-coded percentages (3/12/22/36/75/92/100)
whether or not the underlying work had happened. This tracker is the
single source of truth instead:

- Steps are registered up front and move pending -> running ->
  done/failed/skipped only when the real work starts/finishes/fails.
- Percent is derived from terminal steps / total steps. Nothing here
  advances on a timer, and no caller-supplied percentage is trusted.
- A failed step stays visible with its error detail; the overlay may
  finish once every step is terminal, but it never claims success for a
  step that failed, and it does not finish while steps are still
  pending/running (Esc dismisses it manually).

Thread-safe: the runner thread reports progress while the Qt thread
renders snapshots.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

#: The startup steps main.py actually performs, in order. Shared by the
#: UI (which registers them before the overlay shows) and the runner
#: (which transitions them as work happens) so names cannot drift.
BOOT_STEPS = (
    "Load configuration",
    "Start attention monitor",
    "Start dashboard server",
    "Connect AI backend",
    "Start audio tasks",
    "Finalize startup",
)

PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
SKIPPED = "skipped"
TERMINAL = frozenset({DONE, FAILED, SKIPPED})
VALID_STATUSES = frozenset({PENDING, RUNNING, DONE, FAILED, SKIPPED})


@dataclass
class BootStep:
    name: str
    status: str = PENDING
    detail: str = ""
    started_at: float | None = None
    finished_at: float | None = None

    @property
    def elapsed_seconds(self) -> float | None:
        if self.started_at is None:
            return None
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return max(0.0, end - self.started_at)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "elapsed_seconds": self.elapsed_seconds,
        }


class BootProgress:
    """Ordered startup steps with derived percent. No timers, no faking."""

    def __init__(
        self,
        steps: tuple[str, ...] | list[str] = (),
        *,
        clock: Callable[[], float] | None = None,
    ):
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._steps: dict[str, BootStep] = {}
        self._tip = ""
        self._created_at = self._clock()
        for name in steps:
            self.add_step(name)

    # -- registration -----------------------------------------------------
    def add_step(self, name: str) -> BootStep:
        name = str(name or "").strip()
        with self._lock:
            step = self._steps.get(name)
            if step is None:
                step = BootStep(name=name)
                self._steps[name] = step
            return step

    # -- transitions --------------------------------------------------------
    def set_status(self, name: str, status: str, detail: str = "") -> dict:
        status = str(status or "").strip().lower()
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid boot step status: {status!r}")
        step = self.add_step(name)
        with self._lock:
            now = self._clock()
            if status == RUNNING and step.status != RUNNING:
                step.started_at = now
                step.finished_at = None
            if status in TERMINAL:
                if step.started_at is None:
                    step.started_at = now
                step.finished_at = now
            if status == PENDING:
                step.started_at = None
                step.finished_at = None
            step.status = status
            if detail:
                step.detail = str(detail)
            if status == RUNNING:
                self._tip = detail or f"{step.name}..."
            elif status == DONE:
                self._tip = detail or f"{step.name} done"
            elif status == FAILED:
                self._tip = detail or f"{step.name} failed"
            elif status == SKIPPED:
                self._tip = detail or f"{step.name} skipped"
        return self.snapshot()

    def start(self, name: str, detail: str = "") -> dict:
        return self.set_status(name, RUNNING, detail)

    def complete(self, name: str, detail: str = "") -> dict:
        return self.set_status(name, DONE, detail)

    def fail(self, name: str, detail: str = "") -> dict:
        return self.set_status(name, FAILED, detail)

    def skip(self, name: str, detail: str = "") -> dict:
        return self.set_status(name, SKIPPED, detail)

    def set_tip(self, tip: str) -> None:
        """Free-text status line. Does not move progress by itself."""
        with self._lock:
            self._tip = str(tip or "")

    # -- reporting ----------------------------------------------------------
    def snapshot(self) -> dict:
        with self._lock:
            steps = [step.to_dict() for step in self._steps.values()]
            tip = self._tip
            created_at = self._created_at
        total = len(steps)
        terminal = sum(1 for s in steps if s["status"] in TERMINAL)
        failed = [s["name"] for s in steps if s["status"] == FAILED]
        current = next(
            (s["name"] for s in steps if s["status"] == RUNNING),
            next((s["name"] for s in steps if s["status"] == PENDING), ""),
        )
        return {
            "steps": steps,
            "total": total,
            "terminal": terminal,
            # Derived only from real transitions. 100 means every step
            # reached a terminal state -- check "failed" for success.
            "percent": int(round(terminal * 100 / total)) if total else 0,
            "complete": total > 0 and terminal == total,
            "succeeded": total > 0 and terminal == total and not failed,
            "failed": failed,
            "current": current,
            "tip": tip,
            "elapsed_seconds": max(0.0, self._clock() - created_at),
        }
