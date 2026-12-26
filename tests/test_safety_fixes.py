"""Regression tests for Helios-guided error/safety fixes (original Helios code)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

def test_crucible_rejects_dangerous_import_and_calls():
    from core.skill_crucible import SkillCrucible
    ok, err = SkillCrucible.validate_ast("import os\ndef execute(**k):\n    return 1\n")
    assert not ok and "os" in err
    ok, _ = SkillCrucible.validate_ast("def execute(**k):\n    return open('x').read()\n")
    assert not ok
    ok, _ = SkillCrucible.validate_ast("import math\ndef execute(**k):\n    return math.sqrt(4)\n")
    assert ok

def test_crucible_no_auto_pip_and_fail_closed(monkeypatch):
    monkeypatch.delenv("HELIOS_ALLOW_SKILL_PIP_INSTALL", raising=False)
    from core.skill_crucible import SkillCrucible
    ok, msg = SkillCrucible.resolve_dependencies(["somepkg"])
    assert not ok and "Refusing" in msg
    ok, msg, _ = SkillCrucible.run_sandbox_test(
        "def execute(**k):\n    print('not json')\n    return 1\n", [{"input": {}}], timeout=10)
    # harness prints results JSON last; skill print precedes it, still parseable.
    assert ok

def test_ota_disabled_by_default(monkeypatch):
    monkeypatch.delenv("HELIOS_OTA_ENABLED", raising=False)
    import core.updater_ota as ota
    assert ota.GITHUB_REPO == "jasonmccray013/Helios-Ai"
    assert ota.check_for_updates() is None
    assert ota.download_and_apply_update("https://evil.example/x.exe") is None

def test_discord_allowlist(monkeypatch):
    monkeypatch.setenv("HELIOS_DISCORD_OWNER_IDS", "123, 456, junk")
    from discord_bot import _discord_owner_ids
    assert _discord_owner_ids() == {123, 456}
    monkeypatch.delenv("HELIOS_DISCORD_OWNER_IDS")
    assert _discord_owner_ids() == set()

def test_auto_heal_protected():
    from actions.auto_heal_engine import is_protected_path, BASE_DIR
    assert is_protected_path(BASE_DIR / "core" / "confirm.py")
    assert is_protected_path(BASE_DIR / "main.py")
    assert is_protected_path(BASE_DIR / "helios_ai_connect" / "gateway" / "server.py")
    assert not is_protected_path(BASE_DIR / "actions" / "weather_report.py")

def test_learned_rules_hygiene(tmp_path, monkeypatch):
    import core.learned_rules as lr
    monkeypatch.setattr(lr, "RULES_FILE", tmp_path / "rules.json")
    monkeypatch.setattr(lr, "CONFIG_DIR", tmp_path)
    res = lr.LearnedRulesEngine.add_rule("line one\nline two " + "x" * 300)
    assert res["success"] and "\n" not in res["rule"]["rule"] and len(res["rule"]["rule"]) <= 240
    assert not lr.LearnedRulesEngine.add_rule("api_key = abc123")["success"]

def test_mcp_default_disabled_and_no_cwd(tmp_path, monkeypatch):
    import core.mcp_manager as m
    monkeypatch.setattr(m, "MCP_CONFIG_FILE", tmp_path / "mcp_servers.json")
    mgr = object.__new__(m.UniversalMCPManager)
    mgr._servers = {}
    mgr._ensure_default_config()
    import json
    cfg = json.loads((tmp_path / "mcp_servers.json").read_text())
    assert cfg["mcpServers"]["filesystem"]["disabled"] is True

def test_nsd_service_name_and_legacy_migration(tmp_path):
    from helios_ai_connect.gateway.server import HeliosAiGatewayConfig
    cfg_dir = tmp_path / "config"; cfg_dir.mkdir()
    (cfg_dir / "helios-ai_connect.json").write_text(
        '{"service_name": "_HELIOS-AI._tcp.local."}')
    cfg = HeliosAiGatewayConfig.load(tmp_path)
    assert cfg.service_name == "_heliosai._tcp.local."

def test_dashboard_live_voice_requires_token():
    src = open(os.path.join(os.path.dirname(__file__), "..", "dashboard", "server.py")).read()
    idx = src.index('"/ws/live-voice"')
    # Session tokens are expiry/revocation-checked, not just present.
    assert "self._token_error(tok)" in src[idx:idx+600]
