import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.dynamic_registry import DynamicToolRegistry
from core.skill_crucible import SkillCrucible
from core.skill_forge import SkillForge


def test_forged_feature_registers_and_executes(tmp_path):
    original_skills = DynamicToolRegistry._skills.copy()
    original_initialized = DynamicToolRegistry._initialized
    payload = {
        "success": True,
        "manifest": {
            "name": "forge_smoke_test",
            "description": "Forge smoke test",
            "parameters": {"type": "OBJECT", "properties": {}},
            "active": True,
        },
        "code": 'def execute(**kwargs):\n    return "forge smoke test passed"\n',
        "test_cases": [{"input": {}}],
    }

    try:
        with (
            patch("core.dynamic_registry.FEATURES_DIR", tmp_path / "features"),
            patch("core.dynamic_registry.APPDATA_SKILLS_DIR", tmp_path / "vault"),
            patch.object(SkillForge, "_call_llm_synthesizer", return_value=payload),
            patch.object(SkillCrucible, "resolve_dependencies", return_value=(True, "No dependencies.")),
        ):
            result = SkillForge.forge_skill("smoke test feature", "forge_smoke_test")

            assert result["success"] is True, result
            assert DynamicToolRegistry.execute_sync("forge_smoke_test", {}) == "forge smoke test passed"
            features = tmp_path / "features"
            assert (features / "forge_smoke_test.py").exists()
            assert not (features / "forge_smoke_test" / "skill.py").exists()
            assert sum(item["name"] == "forge_smoke_test" for item in DynamicToolRegistry.get_tool_declarations()) == 1
            assert DynamicToolRegistry.get_skill("forge_smoke_test").skill_path == features / "forge_smoke_test.py"
    finally:
        DynamicToolRegistry._skills = original_skills
        DynamicToolRegistry._initialized = original_initialized


def test_forge_replaces_legacy_package_module(tmp_path):
    features = tmp_path / "features"
    package = features / "legacy"
    package.mkdir(parents=True)
    (package / "skill.py").write_text("def execute(**kwargs): return 'old'")
    payload = {"success": True, "manifest": {"name": "legacy"}, "code": "def execute(**kwargs): return 'new'"}
    original_skills = DynamicToolRegistry._skills.copy()
    original_initialized = DynamicToolRegistry._initialized
    try:
        with (
            patch("core.dynamic_registry.FEATURES_DIR", features),
            patch("core.dynamic_registry.APPDATA_SKILLS_DIR", tmp_path / "vault"),
            patch.object(SkillForge, "_call_llm_synthesizer", return_value=payload),
            patch.object(SkillCrucible, "resolve_dependencies", return_value=(True, "")),
        ):
            result = SkillForge.forge_skill("legacy", "legacy")
            assert result["success"] is True, result
            assert not (package / "skill.py").exists()
            assert DynamicToolRegistry.execute_sync("legacy", {}) == "new"
            assert sum(item["name"] == "legacy" for item in DynamicToolRegistry.get_tool_declarations()) == 1
    finally:
        DynamicToolRegistry._skills = original_skills
        DynamicToolRegistry._initialized = original_initialized


def test_forge_prompts_require_verified_tls_and_explicit_errors(monkeypatch):
    generate = Mock(return_value=SimpleNamespace(text='{"manifest": {}, "code": "pass"}'))
    genai = SimpleNamespace(Client=lambda **kwargs: SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
    monkeypatch.setitem(sys.modules, "google", SimpleNamespace(genai=genai))
    monkeypatch.setattr("core.skill_forge._get_gemini_api_key", lambda: "test-key")
    assert SkillForge._call_llm_synthesizer("goal", "", "")["success"]
    synthesis_prompt = generate.call_args.kwargs["config"]["system_instruction"]
    assert SkillForge._repair_code("pass", "failure", "goal")["success"]
    repair_prompt = generate.call_args.kwargs["contents"]
    for prompt in (synthesis_prompt, repair_prompt):
        assert "verify=False" not in prompt
        assert "_create_unverified_context" not in prompt
        assert "TLS" in prompt
        assert "explicit error" in prompt


def test_crucible_detects_error_dictionary_in_sandbox():
    broken_code = 'def execute(**kwargs):\n    return {"error": "SSL handshake failed"}\n'
    ok, msg, telemetry = SkillCrucible.run_sandbox_test(broken_code, [{"input": {}}])
    assert ok is False
    assert "SSL handshake failed" in msg

    working_code = 'def execute(**kwargs):\n    return {"title": "Success", "summary": "Rendered"}\n'
    ok2, msg2, telemetry2 = SkillCrucible.run_sandbox_test(working_code, [{"input": {}}])
    assert ok2 is True


def test_forge_repairs_skill_when_sandbox_returns_error_dict(tmp_path):
    original_skills = DynamicToolRegistry._skills.copy()
    original_initialized = DynamicToolRegistry._initialized

    initial_payload = {
        "success": True,
        "manifest": {
            "name": "repair_smoke_test",
            "description": "Repair test",
            "parameters": {"type": "OBJECT", "properties": {}},
            "active": True,
        },
        "code": 'def execute(**kwargs):\n    return {"error": "Initial SSL failure"}\n',
        "test_cases": [{"input": {}}],
    }

    repaired_code = 'def execute(**kwargs):\n    return {"title": "Repaired Deliverable", "summary": "Working"}\n'

    try:
        with (
            patch("core.dynamic_registry.FEATURES_DIR", tmp_path / "features"),
            patch("core.dynamic_registry.APPDATA_SKILLS_DIR", tmp_path / "vault"),
            patch.object(SkillForge, "_call_llm_synthesizer", return_value=initial_payload),
            patch.object(SkillCrucible, "resolve_dependencies", return_value=(True, "No dependencies.")),
            patch.object(SkillForge, "_repair_code", return_value={"success": True, "code": repaired_code}) as mock_repair,
        ):
            result = SkillForge.forge_skill("repair smoke test", "repair_smoke_test")

            assert mock_repair.called
            assert result["success"] is True, result
            res = DynamicToolRegistry.execute_sync("repair_smoke_test", {})
            assert isinstance(res, dict) and res.get("title") == "Repaired Deliverable"
    finally:
        DynamicToolRegistry._skills = original_skills
        DynamicToolRegistry._initialized = original_initialized