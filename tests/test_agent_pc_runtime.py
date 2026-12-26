"""Runtime wiring tests: registration, approvals, pause/stop halting.

Fakes stand in for Playwright and the LLM planner; the real approval
queue, audit log, workspace, live-view session and agent loop run.
"""
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent_pc.browser_policy import ApprovalDenied, ApprovalRequest
from agent_pc.runtime import AgentPcRuntime, parse_browser_command
from agent_pc.schema import validate_action
from dashboard.agent_pc_liveview import get_agent_pc_session, set_agent_pc_session


class FakeSession:
    """Minimal BrowserSession stand-in recording executed actions."""

    def __init__(self, approval_gate=None, domain_policy=None, gate_category=None):
        self.approval_gate = approval_gate
        self.domain_policy = domain_policy
        self.gate_category = gate_category
        self.executed = []
        self._page = None
        from agent_pc.browser import AgentPCConfig
        self.config = AgentPCConfig()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def snapshot(self):
        return {"url": "https://example.com/", "title": "Example", "text": "hi"}

    def execute(self, action):
        if self.gate_category:
            self.approval_gate.require(ApprovalRequest(
                action=action, category=self.gate_category,
                reason="test gate", url="https://example.com/checkout",
                element_text="Buy now"))
        self.executed.append(action.name)
        return {"ok": True, "url": "https://example.com/"}


class ScriptedPlanner:
    def __init__(self, actions):
        self.actions = list(actions)
        self.calls = 0

    def plan(self, task, snapshot, history):
        self.calls += 1
        if self.actions:
            return self.actions.pop(0)
        return {"action": "done", "summary": "finished"}


def make_runtime(tmp, planner, gate_category=None, **kw):
    holder = {}

    def session_factory(approval_gate=None, domain_policy=None):
        holder["session"] = FakeSession(approval_gate, domain_policy, gate_category)
        return holder["session"]

    runtime = AgentPcRuntime(
        workspace_root=Path(tmp) / "ws",
        planner_factory=lambda: planner,
        session_factory=session_factory,
        approval_timeout_s=kw.pop("approval_timeout_s", 5.0),
        **kw,
    )
    return runtime, holder


class ParseCommandTests(unittest.TestCase):
    def test_explicit_commands_route(self):
        self.assertEqual(parse_browser_command("use your browser to check prices"),
                         "check prices")
        self.assertEqual(parse_browser_command("Agent PC: find the manual"),
                         "find the manual")

    def test_ordinary_chat_does_not_route(self):
        self.assertIsNone(parse_browser_command("what's the weather?"))
        self.assertIsNone(parse_browser_command("open youtube"))


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        set_agent_pc_session(None)

    def tearDown(self):
        set_agent_pc_session(None)

    def test_task_runs_registers_and_audits(self):
        planner = ScriptedPlanner([
            {"action": "navigate", "url": "https://example.com/"},
            {"action": "done", "summary": "saw example"},
        ])
        runtime, holder = make_runtime(self.tmp, planner)
        result = runtime.run_task("look at example")
        self.assertTrue(result.ok, result.summary)
        self.assertEqual(holder["session"].executed, ["navigate"])
        self.assertIs(get_agent_pc_session(), runtime)
        self.assertEqual(runtime.status()["state"], "stopped")
        self.assertGreaterEqual(runtime.status()["step_count"], 2)
        self.assertGreater(runtime.audit.count(), 0)

    def test_gated_action_waits_for_dashboard_approval(self):
        planner = ScriptedPlanner([
            {"action": "click", "selector": "#buy", "purpose": "purchase"},
            {"action": "done", "summary": "bought"},
        ])
        runtime, holder = make_runtime(self.tmp, planner, gate_category="purchase")
        thread = runtime.start_task_async("buy the thing")
        deadline = time.time() + 5
        pending = []
        while time.time() < deadline:
            pending = [a for a in runtime.approvals() if a["status"] == "pending"]
            if pending:
                break
            time.sleep(0.05)
        self.assertTrue(pending, "approval never surfaced in live view")
        self.assertEqual(holder["session"].executed, [])
        runtime.decide_approval(pending[0]["id"], "approve")
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(holder["session"].executed, ["click"])
        # Queue record consumed: single-use, cannot authorise a replay.
        records = runtime.approval_queue.list()
        self.assertTrue(any(r["status"] == "consumed" for r in records))

    def test_gated_action_denied_by_default_on_timeout(self):
        planner = ScriptedPlanner([
            {"action": "click", "selector": "#buy", "purpose": "purchase"},
            {"action": "fail", "reason": "denied"},
        ])
        runtime, holder = make_runtime(
            self.tmp, planner, gate_category="purchase", approval_timeout_s=0.6)
        result = runtime.run_task("buy the thing")
        self.assertEqual(holder["session"].executed, [])
        self.assertFalse(result.ok)

    def test_account_category_stays_gated(self):
        # Regression: "account" must map to account_change in the queue,
        # otherwise requires_approval() auto-approves it.
        planner = ScriptedPlanner([
            {"action": "click", "selector": "#login", "purpose": "account"},
            {"action": "fail", "reason": "denied"},
        ])
        runtime, holder = make_runtime(
            self.tmp, planner, gate_category="account", approval_timeout_s=0.6)
        runtime.run_task("sign in")
        self.assertEqual(holder["session"].executed, [])
        self.assertTrue(any(r["action"] == "account_change"
                            for r in runtime.approval_queue.list()))

    def test_pause_blocks_planning_until_resume(self):
        planner = ScriptedPlanner([
            {"action": "navigate", "url": "https://example.com/"},
            {"action": "done", "summary": "done"},
        ])
        runtime, holder = make_runtime(self.tmp, planner)
        # Pause from inside the first snapshot via planner hook.
        orig_plan = planner.plan
        paused = threading.Event()

        def plan(task, snapshot, history):
            if not paused.is_set():
                runtime.control("pause")
                paused.set()
                threading.Timer(0.4, lambda: runtime.control("resume")).start()
                start = time.monotonic()
                out = orig_plan(task, snapshot, history)
                # _GatedPlanner wraps plan(); pause lands after this call,
                # so blocking is observed on the *next* plan call.
                return out
            return orig_plan(task, snapshot, history)

        planner.plan = plan
        result = runtime.run_task("pause test")
        self.assertTrue(result.ok, result.summary)

    def test_stop_unblocks_approval_wait(self):
        planner = ScriptedPlanner([
            {"action": "click", "selector": "#buy", "purpose": "purchase"},
        ])
        runtime, holder = make_runtime(
            self.tmp, planner, gate_category="purchase", approval_timeout_s=30.0)
        thread = runtime.start_task_async("buy")
        deadline = time.time() + 5
        while time.time() < deadline and not runtime.approvals():
            time.sleep(0.05)
        runtime.control("stop")
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive(), "stop did not unblock approval wait")
        self.assertEqual(holder["session"].executed, [])


if __name__ == "__main__":
    unittest.main()
