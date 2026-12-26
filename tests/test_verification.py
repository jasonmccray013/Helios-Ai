"""Post-action verification: verified / unverified / failed outcomes.

The point of every test here is the honesty distinction: a tool claiming
success is not evidence, an unverifiable action is not a failure, and a
re-read that contradicts the claim is.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from core.execution_trace import build_step_model
from core.verification import (
    FAILED,
    NOT_APPLICABLE,
    UNVERIFIED,
    VERIFIED,
    VerificationContext,
    VerificationResult,
    VerifierRegistry,
    annotate_result,
    capture_pre_state,
    set_pending_verification,
    verify_tool_result,
)

NO_SLEEP = lambda _s: None  # noqa: E731


def verify(tool, args=None, result="Done.", pre=None, hooks=None):
    return verify_tool_result(tool, args or {}, result, pre=pre,
                              hooks=hooks or {}, sleeper=NO_SLEEP)


# ---------------------------------------------------------------------------
# Registry mechanics + default classification
# ---------------------------------------------------------------------------

def test_custom_verifier_and_capture():
    reg = VerifierRegistry()
    reg.register("my_tool",
                 lambda ctx: VerificationResult(VERIFIED, "custom", f"pre={ctx.pre}"),
                 capture=lambda tool, args, hooks: "snapshot")
    pre = capture_pre_state("my_tool", {}, registry=reg)
    verdict = verify_tool_result("my_tool", {}, "ok", pre=pre, registry=reg)
    assert verdict.status == VERIFIED
    assert "snapshot" in verdict.detail
    with pytest.raises(ValueError):
        reg.register("my_tool", lambda ctx: None)


def test_verifier_exception_is_unverified_not_failed():
    reg = VerifierRegistry()

    def boom(ctx):
        raise RuntimeError("check broke")

    reg.register("boom_tool", boom)
    verdict = verify_tool_result("boom_tool", {}, "ok", registry=reg)
    assert verdict.status == UNVERIFIED
    assert verdict.method == "verifier_error"


def test_read_only_is_not_applicable():
    assert verify("weather_report", {}, "Sunny").status == NOT_APPLICABLE
    assert verify("file_controller", {"action": "list"}, "a.txt").status == NOT_APPLICABLE
    assert verify("calendar_scheduler", {"action": "list_events"}, "none").status == NOT_APPLICABLE


def test_unknown_mutating_tool_is_unverified_not_success():
    verdict = verify("some_new_tool", {}, "All done, trust me.")
    assert verdict.status == UNVERIFIED
    assert "no post-action check" in verdict.detail
    assert "couldn't verify" in verdict.summary("some_new_tool")


def test_refusal_and_noop_results_are_failed():
    assert verify("reminder", {}, "I need both a date and a time to set a reminder.").status == FAILED
    assert verify("file_controller", {"action": "move", "path": "/tmp/x"},
                  "No destination specified.").status == FAILED
    assert verify("unknown_thing", {}, "Unknown tool: unknown_thing").status == FAILED


def test_confirmation_pending_is_unverified_not_done():
    verdict = verify("computer_settings", {"action": "shutdown"},
                     "[CONFIRMATION_PENDING] I have put a confirmation on screen…")
    assert verdict.status == UNVERIFIED
    assert verdict.method == "confirmation_pending"


def test_background_started_is_unverified():
    assert verify("agent_task", {}, "Task started (ID: 7).").status == UNVERIFIED
    assert verify("manage_local_model", {"action": "pull", "model_name": "x"},
                  "Initiated background download of local model: x.").status == UNVERIFIED


def test_structured_json_failure_is_failed():
    verdict = verify("connect_execute", {},
                     json.dumps({"success": False, "error": "device offline"}))
    assert verdict.status == FAILED
    assert "offline" in verdict.detail
    assert verify("unlock_device", {},
                  json.dumps({"success": False, "error": "not implemented"})).status == FAILED


def test_pending_verification_is_consumed_once_and_cleared_by_capture():
    set_pending_verification({"status": "verified", "method": "device_state_reread",
                              "detail": "device reports on"})
    assert verify("smart_home_control", {"command": "turn on lamp"}).status == VERIFIED
    # Second call has no pending evidence left.
    assert verify("smart_home_control", {"command": "turn on lamp"}).status == UNVERIFIED
    # A stale verdict must not leak into the next tool call.
    set_pending_verification({"status": "verified", "method": "x", "detail": "stale"})
    capture_pre_state("send_message", {"platform": "whatsapp"})
    assert verify("send_message", {"platform": "whatsapp"},
                  "Message sent.").status == UNVERIFIED


# ---------------------------------------------------------------------------
# Files and artifacts
# ---------------------------------------------------------------------------

def test_file_write_verified_and_failed(tmp_path):
    target = tmp_path / "note.txt"
    args = {"file_path": str(target), "content": "hello"}
    pre = capture_pre_state("file_write", args)
    target.write_text("hello", encoding="utf-8")
    assert verify("file_write", args, "Successfully wrote", pre=pre).status == VERIFIED

    target.write_text("different", encoding="utf-8")
    assert verify("file_write", args, "Successfully wrote", pre=pre).status == FAILED

    target.unlink()
    assert verify("file_write", args, "Successfully wrote", pre=pre).status == FAILED


def test_file_edit_verified_failed_and_unchanged(tmp_path):
    target = tmp_path / "code.py"
    target.write_text("x = 1\n", encoding="utf-8")
    args = {"file_path": str(target), "old_string": "x = 1", "new_string": "x = 2"}
    pre = capture_pre_state("file_edit", args)
    target.write_text("x = 2\n", encoding="utf-8")
    assert verify("file_edit", args, "Edited", pre=pre).status == VERIFIED

    target.write_text("x = 1\n", encoding="utf-8")
    assert verify("file_edit", args, "Edited", pre=pre).status == FAILED

    # New text already present and file untouched: cannot credit the edit.
    target.write_text("x = 2\n", encoding="utf-8")
    pre2 = capture_pre_state("file_edit", args)
    assert verify("file_edit", args, "Edited", pre=pre2).status == UNVERIFIED


def test_file_controller_create_delete_move_rename(tmp_path):
    target = tmp_path / "a.txt"
    args = {"action": "create_file", "path": str(tmp_path), "name": "a.txt",
            "content": "data"}
    pre = capture_pre_state("file_controller", args)
    target.write_text("data", encoding="utf-8")
    assert verify("file_controller", args, "File created: a.txt", pre=pre).status == VERIFIED

    dest = tmp_path / "sub"
    dest.mkdir()
    move_args = {"action": "move", "path": str(tmp_path), "name": "a.txt",
                 "destination": str(dest)}
    pre = capture_pre_state("file_controller", move_args)
    target.rename(dest / "a.txt")
    assert verify("file_controller", move_args, "Moved", pre=pre).status == VERIFIED

    del_args = {"action": "delete", "path": str(dest), "name": "a.txt"}
    pre = capture_pre_state("file_controller", del_args)
    (dest / "a.txt").unlink()
    assert verify("file_controller", del_args, "Moved to Trash", pre=pre).status == VERIFIED
    # Deleting what never existed is not a success.
    pre = capture_pre_state("file_controller", del_args)
    assert verify("file_controller", del_args, "Moved to Trash", pre=pre).status == FAILED

    (tmp_path / "old.txt").write_text("x", encoding="utf-8")
    ren_args = {"action": "rename", "path": str(tmp_path), "name": "old.txt",
                "new_name": "new.txt"}
    pre = capture_pre_state("file_controller", ren_args)
    (tmp_path / "old.txt").rename(tmp_path / "new.txt")
    assert verify("file_controller", ren_args, "Renamed", pre=pre).status == VERIFIED


def test_artifact_verified_missing_and_unchanged(tmp_path):
    out = tmp_path / "deck.pptx"
    args = {"title": "Deck"}
    pre = capture_pre_state("presentation_builder", args)
    out.write_bytes(b"PK\x03\x04fake")
    verdict = verify("presentation_builder", args,
                     f"Presentation created: {out}", pre=pre)
    assert verdict.status == VERIFIED

    missing = tmp_path / "gone.pptx"
    verdict = verify("presentation_builder", args,
                     f"Presentation created: {missing}", pre=pre)
    assert verdict.status == FAILED

    verdict = verify("presentation_builder", args, "Presentation created.", pre=pre)
    assert verdict.status == UNVERIFIED


# ---------------------------------------------------------------------------
# Processes and settings
# ---------------------------------------------------------------------------

def test_open_app_process_check():
    hooks = {"process_running": lambda app: True}
    assert verify("open_app", {"app_name": "Spotify"}, "Opened Spotify successfully",
                  hooks=hooks).status == VERIFIED

    hooks = {"process_running": lambda app: False}
    # Known process name: absence after polling is a real failure.
    assert verify("open_app", {"app_name": "Spotify"}, "Opened Spotify successfully",
                  hooks=hooks).status == FAILED
    # Unknown app may run under another name: unverified, not failed.
    assert verify("open_app", {"app_name": "ObscureTool"}, "Opened",
                  hooks=hooks).status == UNVERIFIED

    hooks = {"process_running": lambda app: None}
    assert verify("open_app", {"app_name": "Spotify"}, "Opened",
                  hooks=hooks).status == UNVERIFIED


def test_kill_process_check():
    hooks = {"process_present": lambda pid, name: False}
    assert verify("kill_process", {"process_name": "chrome"}, "closed",
                  hooks=hooks).status == VERIFIED
    hooks = {"process_present": lambda pid, name: True}
    assert verify("system_manager", {"action": "kill", "pid": 123}, "closed",
                  hooks=hooks).status == FAILED
    assert verify("system_manager", {"action": "status"}, "{}").status == NOT_APPLICABLE


def test_volume_set_and_up_reread():
    hooks = {"volume_get": lambda: 50, "brightness_get": lambda: None}
    assert verify("computer_settings", {"action": "volume_set", "value": 50},
                  "Volume set to 50%.", hooks=hooks).status == VERIFIED
    hooks = {"volume_get": lambda: 20, "brightness_get": lambda: None}
    assert verify("computer_settings", {"action": "volume_set", "value": 50},
                  "Volume set to 50%.", hooks=hooks).status == FAILED

    levels = iter([40, 45, 45, 45, 45])
    hooks = {"volume_get": lambda: next(levels), "brightness_get": lambda: None}
    pre = capture_pre_state("computer_settings", {"action": "volume_up"}, hooks)
    assert verify("computer_settings", {"action": "volume_up"}, "Volume up",
                  pre=pre, hooks=hooks).status == VERIFIED


def test_gui_setting_is_unverified():
    verdict = verify("computer_settings", {"action": "close_window"}, "Done.")
    assert verdict.status == UNVERIFIED


# ---------------------------------------------------------------------------
# Local stores: calendar, reminder, memory, undo, todo
# ---------------------------------------------------------------------------

def test_calendar_add_and_delete_reread():
    store = {"events": []}
    hooks = {"calendar_events": lambda: list(store["events"])}
    args = {"action": "add_event", "title": "Dentist", "date": "2027-01-05",
            "time": "09:30"}
    pre = capture_pre_state("calendar_scheduler", args, hooks)
    # Handler claimed success but the save silently failed.
    assert verify("calendar_scheduler", args, "Event scheduled",
                  pre=pre, hooks=hooks).status == FAILED
    store["events"].append({"id": "abc", "title": "Dentist",
                            "date": "2027-01-05", "time": "09:30"})
    assert verify("calendar_scheduler", args, "Event scheduled",
                  pre=pre, hooks=hooks).status == VERIFIED

    del_args = {"action": "delete_event", "event_id": "abc"}
    pre = capture_pre_state("calendar_scheduler", del_args, hooks)
    store["events"] = []
    assert verify("calendar_scheduler", del_args, "Event removed",
                  pre=pre, hooks=hooks).status == VERIFIED


def test_reminder_scheduler_query(monkeypatch):
    args = {"date": "2027-01-05", "time": "09:30", "message": "x"}
    if not sys.platform.startswith("win"):
        assert verify("reminder", args, "Reminder set").status == UNVERIFIED
    monkeypatch.setattr("core.verification.sys.platform", "win32")
    hooks = {"command_runner": lambda argv: (0, "")}
    assert verify("reminder", args, "Reminder set", hooks=hooks).status == VERIFIED
    hooks = {"command_runner": lambda argv: (1, "not found")}
    assert verify("reminder", args, "Reminder set", hooks=hooks).status == FAILED


def test_save_memory_reread_and_no_value_leak():
    hooks = {"memory_loader": lambda: {"notes": {"fav": {"value": "secret-ish"}}}}
    verdict = verify("save_memory",
                     {"category": "notes", "key": "fav", "value": "secret-ish"},
                     "ok", hooks=hooks)
    assert verdict.status == VERIFIED
    assert "secret-ish" not in json.dumps(verdict.to_dict())

    hooks = {"memory_loader": lambda: {"notes": {}}}
    assert verify("save_memory", {"category": "notes", "key": "fav", "value": "v"},
                  "ok", hooks=hooks).status == FAILED
    assert verify("save_memory", {"category": "notes"}, "ok",
                  hooks=hooks).status == FAILED


def test_undo_and_todo_reread():
    history = {"items": ["moved a.txt"]}
    hooks = {"undo_history": lambda: list(history["items"])}
    pre = capture_pre_state("undo", {"action": "undo"}, hooks)
    history["items"] = []
    assert verify("undo", {"action": "undo"}, "Undone: moved a.txt",
                  pre=pre, hooks=hooks).status == VERIFIED
    assert verify("undo", {"action": "list"}, "…", hooks=hooks).status == NOT_APPLICABLE

    todos = [{"id": 1, "task": "x", "status": "pending"}]
    hooks = {"todo_reader": lambda: todos}
    assert verify("todo_write", {"todos": todos}, "plan", hooks=hooks).status == VERIFIED
    hooks = {"todo_reader": lambda: []}
    assert verify("todo_write", {"todos": todos}, "plan", hooks=hooks).status == FAILED


# ---------------------------------------------------------------------------
# Commands, messaging, connect, workspace
# ---------------------------------------------------------------------------

def test_command_exit_codes():
    assert verify("bash", {}, "hi\n[Process finished with exit code 0]").status == VERIFIED
    assert verify("bash", {}, "boom\n[Process finished with exit code 2]").status == FAILED
    assert verify("python_repl", {},
                  "Traceback (most recent call last):\nValueError").status == FAILED
    assert verify("git_manager", {"action": "commit"},
                  "[main abc] msg\n[Process finished with exit code 0]").status == VERIFIED


def test_messaging_evidence_levels():
    # GUI keystrokes: no read-back exists.
    assert verify("send_message", {"platform": "whatsapp"},
                  "Message sent to Sam via WhatsApp.").status == UNVERIFIED
    assert verify("instagram_send_dm", {"recipient": "sam"},
                  "Direct message sent to @sam.").status == UNVERIFIED
    # Provider returned a media URL: confirmed publication.
    assert verify("instagram_post_photo", {},
                  "Successfully published! Post URL: "
                  "https://www.instagram.com/p/ABC123/").status == VERIFIED
    assert verify("send_message", {"platform": "instagram", "mode": "upload"},
                  "Instagram Photo published: None (opened in browser)").status == UNVERIFIED
    # SMTP acceptance.
    assert verify("send_message", {"platform": "gmail"},
                  "Email successfully sent to a@b.c with subject 'x'.").status == VERIFIED


def test_connect_acknowledgements():
    ok = json.dumps({"success": True, "action": "flashlight_on", "device": "phone"})
    assert verify("connect_execute", {}, ok).status == VERIFIED
    pair = json.dumps({"success": True, "pairing": {"pairing_code": "123456"}})
    verdict = verify("connect_pair_device", {}, pair)
    assert verdict.status == VERIFIED
    assert "123456" not in json.dumps(verdict.to_dict())
    disc = json.dumps({"success": True, "disconnected": False})
    assert verify("connect_disconnect_device", {}, disc).status == UNVERIFIED
    assert verify("connect_list_devices", {}, "{}").status == NOT_APPLICABLE


def test_google_workspace_send_and_calendar():
    assert verify("google_workspace", {"service": "gmail", "action": "send"},
                  "Email successfully sent to a@b.c").status == VERIFIED
    assert verify("workspace_gmail_send", {"action": "send"},
                  "Email successfully sent to a@b.c").status == VERIFIED
    assert verify("google_workspace", {"service": "gmail", "action": "list"},
                  "messages").status == NOT_APPLICABLE


# ---------------------------------------------------------------------------
# Annotation + trace surfacing
# ---------------------------------------------------------------------------

def test_annotate_result_shapes():
    unverified = VerificationResult(UNVERIFIED, "gui_input", "no read-back")
    assert annotate_result("Sent.", unverified).endswith("[Unverified: no read-back]")

    payload = annotate_result(json.dumps({"success": True}), unverified)
    parsed = json.loads(payload)  # still parseable JSON
    assert parsed["verification"]["status"] == UNVERIFIED

    annotated = annotate_result({"result": "x"}, unverified)
    assert annotated["_verification"]["status"] == UNVERIFIED

    na = VerificationResult(NOT_APPLICABLE, "read_only", "read-only")
    assert annotate_result("Sunny", na) == "Sunny"  # no noise on reads


def test_trace_model_carries_verification_and_redacts():
    model = build_step_model({
        "id": "1", "name": "send_message", "status": "COMPLETED",
        "started_at": 0.0, "ended_at": 0.1,
        "parameters": {"pairing_code": "123456"},
        "result": "sent", "error": None,
        "verification": {"status": "unverified", "method": "gui_input",
                         "detail": "no read-back", "attempts": 1},
    })
    assert model["status"] == "COMPLETED"  # unverified is not a failure
    assert model["verification"]["status"] == "unverified"
    assert "123456" not in json.dumps(model)


def test_summary_never_claims_unverified_success():
    verdict = VerificationResult(UNVERIFIED, "gui_input", "no read-back")
    summary = verdict.summary("send_message")
    assert "couldn't verify" in summary
    assert "completed" not in summary


# ---------------------------------------------------------------------------
# Smart-home service verification
# ---------------------------------------------------------------------------

class _FakeStorage:
    def __init__(self, device):
        self.device = dict(device)
        self.updates = []
        self.activity = []

    def get_device(self, device_id):
        return dict(self.device) if str(self.device["id"]) == str(device_id) else None

    def get_provider_account(self, account_id):
        return {"credentials": {}}

    def update_device(self, device_id, name=None, room=None, is_on=None, traits=None):
        self.updates.append({"is_on": is_on, "traits": traits})
        if is_on is not None:
            self.device["is_on"] = is_on
        if traits:
            self.device["traits"] = {**self.device.get("traits", {}), **traits}

    def log_activity(self, title, detail):
        self.activity.append((title, detail))

    def list_devices(self, search="", room=""):
        return [dict(self.device)]


def _service_with_provider(provider, device=None):
    from smart_home.service import SmartHomeService

    device = device or {"id": "1", "name": "Lamp", "provider_key": "fake",
                        "provider_account_id": "a1", "is_on": False,
                        "traits": {}, "room": "Home", "device_type": "light"}
    storage = _FakeStorage(device)
    service = SmartHomeService(storage=storage, verification_sleeper=NO_SLEEP)
    service._registry = type("R", (), {"get": lambda self, key: provider})()
    return service, storage


def test_smart_home_verified_from_provider_reread():
    from smart_home.providers.base import SmartHomeProvider

    class Provider(SmartHomeProvider):
        def execute(self, device, action, payload):
            return {"is_on": True, "traits": {}, "state_reread": True,
                    "detail": "Lamp turned on."}

    service, storage = _service_with_provider(Provider())
    result = service.execute_device_action("1", "power", {"is_on": True})
    assert result["verification"]["status"] == VERIFIED
    assert storage.device["is_on"] is True


def test_smart_home_failed_when_device_state_contradicts():
    from smart_home.providers.base import SmartHomeProvider

    class Provider(SmartHomeProvider):
        def execute(self, device, action, payload):
            # Command accepted, but the re-read still shows off.
            return {"is_on": False, "traits": {}, "state_reread": True,
                    "detail": "Lamp turned on."}

        def get_status(self, device):
            return {"online": True, "is_on": False, "traits": {}}

    service, storage = _service_with_provider(Provider())
    result = service.execute_device_action("1", "power", {"is_on": True})
    assert result["verification"]["status"] == FAILED
    assert "still reports" in result["detail"]
    assert "turned on" not in result["detail"]
    # Stored state follows the observation, not the claim.
    assert storage.device["is_on"] is False


def test_smart_home_unverified_without_state_readback():
    from smart_home.providers.base import SmartHomeProvider

    service, storage = _service_with_provider(SmartHomeProvider())
    result = service.execute_device_action("1", "power", {"is_on": True})
    assert result["verification"]["status"] == UNVERIFIED
    assert "unconfirmed" in result["detail"]
    # The claim must not overwrite stored state.
    assert storage.updates == []
    assert storage.device["is_on"] is False


def test_smart_home_verified_via_get_status():
    from smart_home.providers.base import SmartHomeProvider

    class Provider(SmartHomeProvider):
        def execute(self, device, action, payload):
            return {"is_on": True, "traits": {"brightness": 80},
                    "detail": "Lamp updated."}

        def get_status(self, device):
            return {"online": True, "is_on": True, "traits": {"brightness": 80}}

    service, _storage = _service_with_provider(Provider())
    result = service.execute_device_action("1", "brightness", {"brightness": 80})
    assert result["verification"]["status"] == VERIFIED
    assert result["verification"]["method"] == "status_reread"


def test_smart_home_execute_command_aggregates_verification():
    from smart_home.providers.base import SmartHomeProvider

    service, _storage = _service_with_provider(SmartHomeProvider())
    result = service.execute_command("turn on the lamp")
    assert result["verification"]["status"] == UNVERIFIED
    assert "unconfirmed" in result["detail"]


def test_atomberg_rejected_command_raises(monkeypatch):
    from smart_home.providers import builtin

    class FakeClient:
        def __init__(self, *a):
            pass

        def send_command(self, device_id, command):
            return False

        def device_state(self):
            return []

    monkeypatch.setattr(builtin, "AtombergCloudClient", FakeClient)
    provider = builtin.AtombergProvider()
    device = {"name": "Fan", "external_id": "d1", "traits": {},
              "provider_credentials": {"api_key": "k", "refresh_token": "r"}}
    with pytest.raises(ValueError, match="rejected"):
        provider.execute(device, "power", {"is_on": True})


def test_home_assistant_reread_failure_is_unverified_shape(monkeypatch):
    from smart_home.providers.home_assistant import (
        HomeAssistantError,
        HomeAssistantProvider,
    )

    class FakeClient:
        def call_service(self, domain, service, data):
            return []

        def state(self, entity_id):
            raise HomeAssistantError("boom")

    provider = HomeAssistantProvider()
    monkeypatch.setattr(provider, "_client", lambda creds: (None, FakeClient()))
    device = {"name": "Lamp", "external_id": "light.lamp", "is_on": False,
              "traits": {"entity_id": "light.lamp"}, "provider_credentials": {}}
    result = provider.execute(device, "power", {"is_on": True})
    assert result["state_reread"] is False
    assert "unconfirmed" in result["detail"]


def test_kasa_update_failure_marks_state_not_reread(monkeypatch):
    from smart_home.providers.builtin import KasaProvider

    class FakeDevice:
        alias = "Plug"
        host = "192.0.2.1"
        is_on = False

        async def turn_on(self):
            self.is_on = True

        async def update(self):
            raise RuntimeError("unreachable")

    provider = KasaProvider()

    async def fake_connect(device):
        return FakeDevice()

    monkeypatch.setattr(provider, "_connect_device", fake_connect)
    device = {"name": "Plug", "external_id": "192.0.2.1", "traits": {},
              "provider_credentials": {}}
    result = asyncio.run(provider._execute_async(device, "power", {"is_on": True}))
    assert result["state_reread"] is False


# ---------------------------------------------------------------------------
# Dispatch wrapper integration (main._execute_tool extracted with stubs,
# the same technique tests/test_media_keys.py uses — main.py itself needs
# the full desktop dependency stack to import)
# ---------------------------------------------------------------------------

def _load_execute_tool():
    import ast
    import time as time_mod
    from types import SimpleNamespace

    from core import verification as vmod
    from core.execution_trace import is_failure_result

    source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    fn = next(node for node in ast.walk(tree)
              if isinstance(node, ast.AsyncFunctionDef) and node.name == "_execute_tool")
    module = ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[]))

    class FunctionResponse:
        def __init__(self, name=None, id=None, response=None):
            self.name, self.id, self.response = name, id, response

    namespace = {
        "asyncio": asyncio,
        "time": time_mod,
        "types": SimpleNamespace(FunctionResponse=FunctionResponse),
        "local_brain": object(),
        "is_failure_result": is_failure_result,
        "capture_pre_state": vmod.capture_pre_state,
        "verify_tool_result": vmod.verify_tool_result,
        "set_pending_verification": vmod.set_pending_verification,
        "annotate_result": vmod.annotate_result,
        "_unverified_result": vmod.unverified,
        "VERIFICATION_FAILED": vmod.FAILED,
        "VERIFICATION_NA": vmod.NOT_APPLICABLE,
        "VERIFICATION_UNVERIFIED": vmod.UNVERIFIED,
        "VERIFICATION_VERIFIED": vmod.VERIFIED,
    }
    exec(compile(module, "main.py", "exec"), namespace)
    return namespace["_execute_tool"], FunctionResponse


class _FakeUI:
    def __init__(self):
        self.traces = []
        self.finished = []
        self.logs = []
        self.subtitles = []

    def emit_execution_trace(self, trace):
        self.traces.append(dict(trace))

    def finish_task_workspace(self, result, status, percent):
        self.finished.append((result, status, percent))

    def write_log(self, text):
        self.logs.append(text)

    def set_live_subtitles(self, speaker, text, interim=False):
        self.subtitles.append(text)


def _run_dispatch(tool, args, impl_result):
    from types import SimpleNamespace

    execute_tool, FunctionResponse = _load_execute_tool()
    ui = _FakeUI()

    async def impl(fc):
        return FunctionResponse(name=fc.name, id=fc.id,
                                response={"result": impl_result})

    controller = SimpleNamespace(ui=ui, _smart_home=None,
                                 _execute_tool_impl=impl, _in_live_tool=True)
    fc = SimpleNamespace(name=tool, args=args, id="call-1",
                         silent_completion=False)
    response = asyncio.run(execute_tool(controller, fc))
    return response, ui, controller


def test_dispatch_unverified_is_completed_but_labelled():
    response, ui, controller = _run_dispatch(
        "send_message", {"platform": "whatsapp", "receiver": "Sam"},
        "Message sent to Sam via WhatsApp.")
    assert response.response["verification"]["status"] == UNVERIFIED
    assert "[Unverified:" in response.response["result"]
    final_trace = ui.traces[-1]
    assert final_trace["status"] == "COMPLETED"  # not a failure
    assert final_trace["verification"]["status"] == UNVERIFIED
    assert ui.finished[-1][1] == "Task ran — unverified."
    assert "couldn't verify" in ui.subtitles[-1]
    assert controller._in_live_tool is False


def test_dispatch_failed_verification_fails_the_task(tmp_path):
    target = tmp_path / "note.txt"
    response, ui, _c = _run_dispatch(
        "file_write", {"file_path": str(target), "content": "hello"},
        "Successfully wrote 5 characters to note.txt.")
    assert response.response["verification"]["status"] == FAILED
    assert ui.traces[-1]["status"] == "FAILED"
    assert ui.finished[-1][1] == "Task failed."


def test_dispatch_verified_file_write(tmp_path):
    target = tmp_path / "note.txt"

    # The fake impl does not write; write it before dispatch so the
    # post-action re-read finds the claimed content.
    target.write_text("hello", encoding="utf-8")
    response, ui, _c = _run_dispatch(
        "file_write", {"file_path": str(target), "content": "hello"},
        "Successfully wrote 5 characters to note.txt.")
    assert response.response["verification"]["status"] == VERIFIED
    assert ui.finished[-1][1] == "Task completed (verified)."
