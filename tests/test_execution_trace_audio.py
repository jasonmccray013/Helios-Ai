import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest

from core.execution_trace import build_step_model, is_failure_result
from core.execution_trace import redact_secrets
from core.voice_spectrum import STATE_COLORS, pcm_frame_to_bins, state_color, state_rgb


@pytest.fixture(scope="module")
def qapp():
    try:
        from PyQt6.QtWidgets import QApplication
        app = QApplication.instance()
        if app is None:
            app = QApplication(["--platform", "offscreen"])
    except ImportError as exc:
        pytest.skip(f"Qt runtime dependencies unavailable: {exc}")
    return app


def test_pcm_fft_bins_detect_frequency_and_silence():
    sample_rate = 16000
    samples = (np.sin(2 * np.pi * 1000 * np.arange(4096) / sample_rate) * 12000).astype(np.int16)
    levels = pcm_frame_to_bins(samples.tobytes(), sample_rate)
    assert len(levels) == 9
    assert max(range(9), key=levels.__getitem__) == 5
    assert levels[5] == pytest.approx(12000 / 32767, rel=0.01)
    assert pcm_frame_to_bins(bytes(4096 * 2), sample_rate) == [0.0] * 9


def test_cyan_standby_glow_colors_are_exact():
    assert state_color("idle") == "#e0fbff"
    assert state_color("standby") == "#e0fbff"
    assert state_color("listening") == "#00e5ff"
    assert state_color("capturing") == "#00e5ff"
    assert state_color("speaking") == "#00e5ff"
    assert state_color("thinking") == "#a855f7"
    assert state_color("executing") == "#22c55e"
    assert state_color("muted") == "#ff3b30"
    assert state_rgb("idle") == (224, 251, 255)
    assert state_rgb("standby") == (224, 251, 255)
    assert state_rgb("listening") == (0, 229, 255)
    assert state_rgb("capturing") == (0, 229, 255)
    assert state_rgb("speaking") == (0, 229, 255)
    assert state_rgb("thinking") == (168, 85, 247)
    assert state_rgb("executing") == (34, 197, 94)
    assert state_rgb("muted") == (255, 59, 48)
    assert STATE_COLORS["reasoning"] == STATE_COLORS["thinking"]


def test_failure_result_detection():
    assert is_failure_result({"error": "unavailable"})
    assert is_failure_result("Tool execution failed: unavailable")
    assert not is_failure_result({"result": "success"})


def test_execution_step_model_status_latency_and_inspect_redaction():
    event = {
        "id": "step-1",
        "name": "service_call",
        "status": "FAILED",
        "started_at": 10.0,
        "ended_at": 10.18,
        "parameters": {
            "api_key": "secret-value",
            "nested": {"password": "do-not-show", "pin": "1234"},
            "message": "******",
        },
        "result": {"error": "authorization: ******"},
        "error": "Tool failed",
    }
    model = build_step_model(event)
    assert model["status"] == "FAILED"
    assert model["latency_ms"] == 180
    assert model["parameters"]["api_key"] == "[REDACTED]"
    assert model["parameters"]["nested"]["password"] == "[REDACTED]"
    assert model["parameters"]["nested"]["pin"] == "[REDACTED]"
    assert "secret-value" not in repr(model)
    assert "do-not-show" not in repr(model)
    assert "private phrase" not in redact_secrets('{"password": "private phrase"}')


def test_failure_trace_card_renders_failed(qapp):
    event = {
        "id": "step-failed",
        "name": "service_call",
        "status": "FAILED",
        "started_at": 10.0,
        "ended_at": 10.18,
        "parameters": {"api_key": "secret-value"},
        "result": {"error": "authorization: ******"},
        "error": "Tool failed",
    }
    from ui import ExecutionTraceCard
    card = ExecutionTraceCard(event)
    assert "FAILED" in card._summary.text()
    assert card._error.text() == "Tool failed"
    assert "secret-value" not in card._details.toPlainText()
    assert card._details.isHidden()
    card._inspect.click()
    assert not card._details.isHidden()
