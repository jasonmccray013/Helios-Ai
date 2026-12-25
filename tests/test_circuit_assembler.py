import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from actions import circuit_assembler as assembler


@pytest.fixture
def hud(monkeypatch, tmp_path):
    module = SimpleNamespace(OUTPUT_DIR=tmp_path, generate_circuit_html=lambda data: "<html></html>")
    monkeypatch.setitem(sys.modules, "core.circuit_hud", module)
    return SimpleNamespace(show_circuit_hud=Mock())


@pytest.mark.parametrize("solved", [None, {}, {"components": [], "wires": [1]}, {"components": [1]}, ["invalid"]])
def test_unknown_circuit_failure_never_dispatches(monkeypatch, hud, solved):
    monkeypatch.setattr(assembler, "solve_circuit_with_ai", lambda **kwargs: solved)
    result = assembler.circuit_assembler(components="ESP32 and LED", player=hud)
    assert result["status"] == "error"
    assert "DHT11" not in str(result)
    hud.show_circuit_hud.assert_not_called()


@pytest.mark.parametrize(("query", "preset"), [
    ("DHT11", assembler.PRESET_DHT11_ARDUINO_PRO_MINI),
    ("HC-SR04", assembler.PRESET_ULTRASONIC_ARDUINO_UNO),
    ("SG90", assembler.PRESET_SERVO_ARDUINO),
])
def test_presets_still_resolve(monkeypatch, hud, query, preset):
    monkeypatch.setattr(assembler, "solve_circuit_with_ai", Mock(side_effect=AssertionError("unexpected AI call")))
    result = assembler.circuit_assembler(components=query, player=hud)
    assert result["status"] == "success"
    assert result["circuit"] == preset
    hud.show_circuit_hud.assert_called_once_with(preset)


def test_ai_circuit_is_dispatched(monkeypatch, hud):
    solved = {"title": "LED", "components": [{"id": "led"}], "wires": [{"from": "a", "to": "b"}]}
    monkeypatch.setattr(assembler, "solve_circuit_with_ai", lambda **kwargs: solved)
    result = assembler.circuit_assembler(components="ESP32 and LED", player=hud)
    assert result["status"] == "success"
    assert result["circuit"] == solved
    hud.show_circuit_hud.assert_called_once_with(solved)


@pytest.mark.parametrize("image", [None, b"image"])
def test_screen_failure_does_not_use_matching_preset(monkeypatch, hud, image):
    monkeypatch.setattr(assembler, "capture_screen_image", lambda: image)
    monkeypatch.setattr(assembler, "solve_circuit_with_ai", lambda **kwargs: None)
    result = assembler.circuit_assembler(action="analyze_screen", query="DHT11", player=hud)
    assert result["status"] == "error"
    assert "DHT11" not in str(result)
    hud.show_circuit_hud.assert_not_called()


def test_hud_failure_is_reported(monkeypatch, hud):
    hud.show_circuit_hud.side_effect = RuntimeError("display failed")
    result = assembler.circuit_assembler(components="DHT11", player=hud)
    assert result["status"] == "error"
    assert "display failed" in result["message"]
