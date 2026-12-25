import json
import socket

from core import dynamic_registry


NAMES = ("ascii_banner", "show_gif", "show_headphones_image", "system_monitor_ascii")


def test_features_registered_once(monkeypatch, tmp_path):
    registry = dynamic_registry.DynamicToolRegistry
    monkeypatch.setattr(dynamic_registry, "APPDATA_SKILLS_DIR", tmp_path / "empty")
    registry.initialize()
    declarations = registry.get_tool_declarations()
    for name in NAMES:
        assert sum(item["name"] == name for item in declarations) == 1
        assert registry.get_skill(name).skill_path == dynamic_registry.FEATURES_DIR / f"{name}.py"


def test_duplicate_registration_is_logged_and_first_is_preserved(monkeypatch, tmp_path, caplog):
    features = tmp_path / "features"
    features.mkdir()
    (features / "one.py").write_text("FEATURE_METADATA = {'name': 'same'}")
    package = features / "two"
    package.mkdir()
    (package / "manifest.json").write_text(json.dumps({"name": "same"}))
    (package / "skill.py").write_text("def execute(): pass")
    monkeypatch.setattr(dynamic_registry, "FEATURES_DIR", features)
    monkeypatch.setattr(dynamic_registry, "APPDATA_SKILLS_DIR", tmp_path / "empty")
    registry = dynamic_registry.DynamicToolRegistry
    assert registry.initialize() == 1
    assert "Duplicate feature name 'same'" in caplog.text
    assert len(registry.get_tool_declarations()) == 1


def test_headphones_image_is_generated_offline(monkeypatch, tmp_path):
    from features import show_headphones_image

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("network")))
    result = show_headphones_image.execute()
    assert "error" not in result
    with open(result["image_path"], "rb") as image:
        assert image.read(8) == b"\x89PNG\r\n\x1a\n"
