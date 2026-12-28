from pathlib import Path


def _html() -> str:
    base_dir = Path(__file__).resolve().parent.parent
    html_file = base_dir / "assets" / "web_background" / "index.html"
    assert html_file.exists(), "assets/web_background/index.html must exist"
    return html_file.read_text(encoding="utf-8")


def test_waveform_centerpiece_is_self_contained():
    content = _html()
    assert "http://" not in content
    assert "https://" not in content
    assert "document.write" not in content
    assert "three.min.js" not in content


def test_waveform_startup_and_bridges():
    content = _html()
    assert "function boot()" in content
    assert "document.readyState" in content
    assert "Math.max" in content
    assert "window.setHeliosAiState" in content
    assert "window.setAudioLevel" in content
    assert "window.HeliosWave" in content
    assert "m here." in content
    # Desktop level is real audio only; no simulated speech amplitude.
    assert "simLevel" not in content


def test_android_waveform_port_present():
    base_dir = Path(__file__).resolve().parent.parent
    kt = (
        base_dir
        / "helios-ai-connect-android/app/src/main/java/com/heliosai/connect/ui"
        / "WaveformBackground.kt"
    )
    assert kt.exists()
    content = kt.read_text(encoding="utf-8")
    assert "0 until 15" in content
    assert "0xFFFFBE5A" in content


def test_opengl_context_sharing_flag():
    import ui
    from PyQt6.QtCore import QCoreApplication, Qt
    assert QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
