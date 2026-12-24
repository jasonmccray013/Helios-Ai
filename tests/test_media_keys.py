import sys
from types import SimpleNamespace
from unittest.mock import Mock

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
