"""Workstream 2 tests: containment, approval gating/expiry, audit
redaction, policy classification, rate limits, credential non-exposure.
Stdlib unittest; also runnable under pytest. Imports only agent_pc
(the new package) — never the app entry points."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent_pc.approvals import ApprovalQueue, ConfirmBannerHook
from agent_pc.audit import AuditLog, redact, redact_url
from agent_pc.credentials import CredentialMissing, CredentialStore
from agent_pc.policy import (
    ActionClass, DomainPolicy, PolicyEngine, RateLimit, RateLimiter,
    assert_loopback_bind, classify_action, requires_approval)
from agent_pc.workspace import AgentWorkspace, PathRefused


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = AgentWorkspace(Path(self.tmp.name) / "ws")

    def test_write_read_list_roundtrip(self):
        self.ws.write_text("notes/a.txt", "hello")
        self.assertEqual(self.ws.read_text("notes/a.txt"), "hello")
        names = [e["name"] for e in self.ws.list_dir("notes")]
        self.assertEqual(names, ["a.txt"])

    def test_traversal_and_absolute_refused(self):
        for bad in ("../escape.txt", "a/../../escape.txt", "/etc/passwd",
                    "~/secret", "C:/Windows/win.ini", "a\\..\\..\\escape"):
            with self.assertRaises(PathRefused, msg=bad):
                self.ws.resolve(bad)

    def test_symlink_inside_refused(self):
        outside = Path(self.tmp.name) / "outside.txt"
        outside.write_text("secret-ish")
        try:
            os.symlink(outside, self.ws.root / "link.txt")
            os.symlink(Path(self.tmp.name), self.ws.root / "linkdir")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        with self.assertRaises(PathRefused):
            self.ws.read_text("link.txt")
        with self.assertRaises(PathRefused):
            self.ws.write_text("linkdir/pwn.txt", "x")
        kinds = {e["name"]: e["kind"] for e in self.ws.list_dir()}
        self.assertEqual(kinds["link.txt"], "symlink_refused")

    def test_secret_paths_refused_read_and_write(self):
        for bad in (".env", "config/api_keys.json", "id_rsa", "key.pem",
                    ".ssh/config", "credentials.json", "my_secret.txt",
                    "ig_session.json"):
            with self.assertRaises(PathRefused, msg=bad):
                self.ws.read_text(bad)
            with self.assertRaises(PathRefused, msg=bad):
                self.ws.write_text(bad, "x")

    def test_windows_reserved_and_trailing_dot_refused(self):
        for bad in ("CON.txt", "nul", "name.", "name "):
            with self.assertRaises(PathRefused, msg=bad):
                self.ws.resolve(bad)

    def test_delete_requires_approval_flag(self):
        self.ws.write_text("gone.txt", "x")
        with self.assertRaises(PathRefused):
            self.ws.delete("gone.txt")
        self.assertTrue(self.ws.exists("gone.txt"))
        self.ws.delete("gone.txt", approved=True)
        self.assertFalse(self.ws.exists("gone.txt"))

    def test_artifact_registry_redacts_source_url(self):
        self.ws.write_text("downloads/report.pdf", "pdf")
        entry = self.ws.register_artifact(
            "downloads/report.pdf", kind="download",
            source_url="https://example.com/r.pdf?token=abc123&x=1",
            metadata={"password": "hunter2"})
        self.assertNotIn("abc123", entry["source_url"])
        self.assertEqual(entry["metadata"]["password"], "[REDACTED]")
        listed = self.ws.list_artifacts(kind="download")
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0]["exists"])
        self.assertEqual(self.ws.get_artifact(entry["id"])["path"],
                         "downloads/report.pdf")

    def test_read_cap(self):
        ws = AgentWorkspace(Path(self.tmp.name) / "small", max_read_bytes=4)
        ws.write_text("big.txt", "12345")
        with self.assertRaises(Exception):
            ws.read_text("big.txt")


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = [1000.0]
        self.path = Path(self.tmp.name) / "approvals.json"
        self.q = ApprovalQueue(self.path, default_timeout=60,
                               clock=lambda: self.now[0])

    def test_read_auto_approved_gated_pending(self):
        self.assertEqual(self.q.create("browse")["status"], "auto_approved")
        for action in ("submit", "send", "purchase", "delete",
                       "account_change"):
            rec = self.q.create(action, url="https://example.com/")
            self.assertEqual(rec["status"], "pending", action)
            self.assertFalse(self.q.check(rec["id"]))

    def test_approve_then_consume_single_use(self):
        rec = self.q.create("purchase", summary="Buy thing $5")
        self.q.approve(rec["id"])
        self.assertTrue(self.q.check(rec["id"]))
        self.assertTrue(self.q.consume(rec["id"]))
        self.assertFalse(self.q.consume(rec["id"]))  # no replay
        self.assertFalse(self.q.check(rec["id"]))

    def test_deny_is_final(self):
        rec = self.q.create("send_email")
        self.q.deny(rec["id"])
        self.assertFalse(self.q.consume(rec["id"]))
        with self.assertRaises(ValueError):
            self.q.approve(rec["id"])

    def test_expiry_defaults_to_deny(self):
        rec = self.q.create("delete_file")
        self.now[0] += 61
        self.assertEqual(self.q.get(rec["id"])["status"], "expired")
        self.assertFalse(self.q.check(rec["id"]))
        self.assertFalse(self.q.consume(rec["id"]))
        with self.assertRaises(ValueError):
            self.q.approve(rec["id"])

    def test_persistence_and_expiry_on_load(self):
        rec = self.q.create("submit", detail={"password": "hunter2"})
        on_disk = self.path.read_text(encoding="utf-8")
        self.assertNotIn("hunter2", on_disk)  # redacted before persist
        q2 = ApprovalQueue(self.path, clock=lambda: self.now[0])
        self.assertEqual(q2.get(rec["id"])["status"], "pending")
        q3 = ApprovalQueue(self.path, clock=lambda: self.now[0] + 3600)
        self.assertEqual(q3.get(rec["id"])["status"], "expired")

    def test_ui_hook_notified_and_failure_safe(self):
        seen = []

        class Hook:
            def notify_pending(self, record):
                seen.append(("pending", record["action"]))
                raise RuntimeError("banner exploded")

            def notify_resolved(self, record):
                seen.append(("resolved", record["status"]))

        self.q.bind_ui_hook(Hook())
        rec = self.q.create("purchase")  # hook raises; queue unaffected
        self.q.approve(rec["id"])
        self.assertEqual(seen, [("pending", "purchase"),
                                ("resolved", "approved")])

    def test_confirm_banner_adapter(self):
        shown = []
        hook = ConfirmBannerHook(lambda t, d: shown.append((t, d)))
        self.q.bind_ui_hook(hook)
        self.q.create("send", summary="Send message to Sam")
        self.assertEqual(shown[0][1], "Send message to Sam")


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = AuditLog(Path(self.tmp.name) / "audit.jsonl")

    def test_record_and_query(self):
        self.log.record("browse", "ok", url="https://example.com/")
        self.log.record("purchase", "denied", url="https://shop.example/",
                        screenshot_ref="shots/shot1.png")
        self.assertEqual(self.log.count(), 2)
        denied = self.log.query(result="denied")
        self.assertEqual(len(denied), 1)
        self.assertEqual(denied[0]["screenshot_ref"], "shot1.png")
        self.assertIn("timestamp", denied[0])

    def test_secrets_never_reach_disk(self):
        self.log.record(
            "login", "ok",
            url="https://example.com/cb?access_token=tok123&next=/home",
            detail={"password": "hunter2",
                    "note": "Authorization: Bearer abc.def.ghi",
                    "nested": {"api_key": "sk-1234567890abcdef"}})
        raw = self.log.path.read_text(encoding="utf-8")
        for secret in ("hunter2", "tok123", "abc.def.ghi",
                       "sk-1234567890abcdef"):
            self.assertNotIn(secret, raw)
        self.assertIn("[REDACTED]", raw)
        self.assertIn("next=%2Fhome", raw)  # non-secret params survive

    def test_redact_url_embedded_password_and_fragment(self):
        out = redact_url("https://user:p4ss@example.com/x#frag")
        self.assertNotIn("p4ss", out)
        self.assertNotIn("frag", out)

    def test_corrupt_lines_skipped(self):
        self.log.record("browse", "ok")
        with open(self.log.path, "a", encoding="utf-8") as fh:
            fh.write("{not json\n")
        self.assertEqual(len(self.log.query()), 1)


class PolicyTests(unittest.TestCase):
    def test_classification(self):
        self.assertEqual(classify_action("browse"), ActionClass.READ)
        self.assertEqual(classify_action("click"), ActionClass.WRITE)
        self.assertEqual(classify_action("purchase"), ActionClass.DESTRUCTIVE)
        self.assertEqual(classify_action("delete"), ActionClass.DESTRUCTIVE)
        self.assertEqual(classify_action("something_new"), ActionClass.WRITE)
        self.assertEqual(classify_action("request", method="GET"),
                         ActionClass.READ)
        self.assertEqual(classify_action("request", method="DELETE"),
                         ActionClass.DESTRUCTIVE)

    def test_approval_gating(self):
        for action in ("submit", "send", "purchase", "delete",
                       "account_change", "unknown_thing"):
            self.assertTrue(requires_approval(action), action)
        for action in ("browse", "read", "search", "screenshot", "click",
                       "type", "fill_form", "download"):
            self.assertFalse(requires_approval(action), action)

    def test_domain_allow_deny(self):
        policy = DomainPolicy(allow=("example.com", "*.example.org"),
                              deny=("bad.example.org",))
        self.assertTrue(policy.check("https://example.com/x")[0])
        self.assertTrue(policy.check("https://a.example.org/x")[0])
        self.assertFalse(policy.check("https://example.org/x")[0])  # apex
        self.assertFalse(policy.check("https://bad.example.org/x")[0])
        self.assertFalse(policy.check("https://other.com/x")[0])
        self.assertFalse(policy.check("file:///etc/passwd")[0])
        self.assertFalse(policy.check("https://u:p@example.com/")[0])

    def test_private_hosts_denied_by_default(self):
        policy = DomainPolicy()
        for url in ("http://localhost:8000/", "http://127.0.0.1/",
                    "http://192.168.1.1/", "http://10.0.0.5/",
                    "http://printer.local/"):
            self.assertFalse(policy.check(url)[0], url)
        self.assertTrue(policy.check("https://example.com/")[0])

    def test_rate_limit_sliding_window(self):
        now = [0.0]
        limiter = RateLimiter({"write": RateLimit(2, 60.0)},
                              clock=lambda: now[0])
        self.assertTrue(limiter.acquire("example.com", "write")[0])
        self.assertTrue(limiter.acquire("example.com", "write")[0])
        allowed, retry = limiter.acquire("example.com", "write")
        self.assertFalse(allowed)
        self.assertGreater(retry, 0)
        self.assertTrue(limiter.acquire("other.com", "write")[0])
        now[0] += 61
        self.assertTrue(limiter.acquire("example.com", "write")[0])

    def test_engine_decision(self):
        engine = PolicyEngine.from_config({
            "deny_domains": ["evil.example"],
            "rate_limits": {"destructive": {"max_events": 1,
                                            "window_seconds": 60}}})
        ok = engine.evaluate("browse", "https://example.com/")
        self.assertTrue(ok.allowed)
        self.assertFalse(ok.requires_approval)
        gated = engine.evaluate("purchase", "https://example.com/")
        self.assertTrue(gated.allowed)
        self.assertTrue(gated.requires_approval)
        limited = engine.evaluate("purchase", "https://example.com/")
        self.assertFalse(limited.allowed)
        denied = engine.evaluate("browse", "https://evil.example/")
        self.assertFalse(denied.allowed)

    def test_loopback_bind_only(self):
        self.assertEqual(assert_loopback_bind("127.0.0.1"), "127.0.0.1")
        with self.assertRaises(ValueError):
            assert_loopback_bind("0.0.0.0")


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.keys = Path(self.tmp.name) / "api_keys.json"
        self.keys.write_text(json.dumps(
            {"example_password": "from-file-secret"}), encoding="utf-8")

    def test_presence_and_inject_without_exposure(self):
        store = CredentialStore(
            api_keys_path=self.keys,
            environ={"HELIOS_AGENT_PC_EXAMPLE_TOKEN": "from-env-secret"})
        self.assertEqual(
            store.presence(["example_password", "example_token", "nope"]),
            {"example_password": True, "example_token": True, "nope": False})
        seen = []
        result = store.inject("example_password",
                              lambda v: seen.append(v) or "filled")
        self.assertEqual(result, "filled")
        self.assertEqual(seen, ["from-file-secret"])  # callback only
        self.assertNotIn("secret", repr(store))

    def test_missing_raises_name_only(self):
        store = CredentialStore(api_keys_path=self.keys, environ={})
        with self.assertRaises(CredentialMissing) as ctx:
            store.inject("missing_thing", lambda v: v)
        self.assertIn("missing_thing", str(ctx.exception))

    def test_bad_names_refused(self):
        store = CredentialStore(api_keys_path=self.keys, environ={})
        for bad in ("../etc/passwd", "a b", "", "9lives"):
            with self.assertRaises(ValueError, msg=bad):
                store.has(bad)


if __name__ == "__main__":
    unittest.main()
