import ast
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from actions import media_keys


@pytest.mark.parametrize(("function", "key"), [
    ("volume_up", "volumeup"),
    ("volume_down", "volumedown"),
    ("volume_mute", "volumemute"),
    ("media_play_pause", "playpause"),
    ("media_next", "nexttrack"),
    ("media_previous", "prevtrack"),
])
def test_media_keys_press_windows_key(monkeypatch, function, key):
    press = Mock()
    monkeypatch.setattr(media_keys.platform, "system", lambda: "Windows")
    monkeypatch.setitem(sys.modules, "pyautogui", SimpleNamespace(press=press))
    assert getattr(media_keys, function)()["status"] == "success"
    press.assert_called_once_with(key)


def test_volume_set_uses_audio_endpoint(monkeypatch):
    endpoint = Mock()
    initialize, uninitialize = Mock(), Mock()
    monkeypatch.setattr(media_keys.platform, "system", lambda: "Windows")
    monkeypatch.setitem(sys.modules, "comtypes", SimpleNamespace(CoInitialize=initialize, CoUninitialize=uninitialize))
    monkeypatch.setitem(sys.modules, "pycaw", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "pycaw.pycaw", SimpleNamespace(
        AudioUtilities=SimpleNamespace(GetSpeakers=lambda: SimpleNamespace(EndpointVolume=endpoint))))
    assert media_keys.volume_set(65)["status"] == "success"
    endpoint.SetMasterVolumeLevelScalar.assert_called_once_with(0.65, None)
    initialize.assert_called_once()
    uninitialize.assert_called_once()


@pytest.mark.parametrize("function", [
    media_keys.volume_up, media_keys.volume_down, media_keys.volume_mute,
    media_keys.media_play_pause, media_keys.media_next, media_keys.media_previous,
    lambda: media_keys.volume_set(50),
])
def test_unsupported_platform_reports_error(monkeypatch, function):
    monkeypatch.setattr(media_keys.platform, "system", lambda: "Linux")
    result = function()
    assert result["status"] == "error"
    assert "not supported" in result["message"]


def test_dispatch_reports_failures(monkeypatch):
    monkeypatch.setattr(media_keys, "volume_up", lambda: {"status": "error", "message": "failed"})
    assert media_keys.execute("volume_up")["status"] == "error"
    assert media_keys.execute("volume_set")["status"] == "error"
    assert media_keys.execute("unknown")["status"] == "error"


def test_main_media_worker_speaks_error(monkeypatch):
    source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    worker = next(node for node in ast.walk(tree)
                  if isinstance(node, ast.FunctionDef) and node.name == "_run_media_control")
    worker.args.args = [ast.arg(arg="self"), ast.arg(arg="intent_res")]
    module = ast.fix_missing_locations(ast.Module(body=[worker], type_ignores=[]))
    namespace = {}
    exec(compile(module, "main.py", "exec"), namespace)
    monkeypatch.setattr(media_keys, "execute", lambda *args: {"status": "error", "message": "unavailable"})
    controller = SimpleNamespace(speak=Mock())
    intent = SimpleNamespace(action="volume_up", parameters={}, voice_ack="Done")
    namespace["_run_media_control"](controller, intent)
    controller.speak.assert_called_once_with("Media control failed: unavailable")


def test_dashboard_media_worker_speaks_error(monkeypatch):
    pytest.importorskip("fastapi")
    from dashboard.server import DashboardServer
    from core import intent_dispatcher

    engine = SimpleNamespace(broadcast_control_json=Mock(), speak_live_text=AsyncMock(), send_text_turn=AsyncMock())
    monkeypatch.setitem(sys.modules, "core.live_voice_engine",
                        SimpleNamespace(LiveVoiceEngine=SimpleNamespace(get_instance=lambda: engine)))
    intent = SimpleNamespace(intent="media_control", action="media_previous", parameters={}, voice_ack="Done")
    monkeypatch.setattr(intent_dispatcher, "get_intent_dispatcher", lambda: SimpleNamespace(resolve=lambda *a, **k: intent))
    monkeypatch.setattr(media_keys, "execute", lambda *args: {"status": "error", "message": "unavailable"})
    websocket = SimpleNamespace(send_text=AsyncMock())
    asyncio.run(DashboardServer._handle_live_speech_command(object(), "previous track", websocket))
    engine.speak_live_text.assert_awaited_once_with("Media control failed: unavailable")
    engine.send_text_turn.assert_not_awaited()
