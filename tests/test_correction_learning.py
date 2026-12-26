"""Correction learning: detection, durable storage, supersede/conflict,
prompt injection, list/review/delete, and no fake success on write failure.
"""
import json
from pathlib import Path

import pytest

import core.learned_rules as lr
from core.learned_rules import LearnedRulesEngine, detect_correction


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(lr, "RULES_FILE", tmp_path / "learned_rules.json")
    monkeypatch.setattr(lr, "CONFIG_DIR", tmp_path)
    return tmp_path / "learned_rules.json"


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected_fragment", [
    ("no, I meant Chrome not Edge", "Prefer Chrome instead of Edge"),
    ("I meant my laptop, not the desktop", None),  # checked loosely below
    ("that's wrong, my favorite color is blue", "favorite color is blue"),
    ("you're wrong: the meeting is on Tuesday", "meeting is on Tuesday"),
    ("actually, call me Jace", "Call the user Jace"),
    ("actually my name is Jason", "user's name is Jason"),
    ("actually, the meeting is on Tuesday", "meeting is on Tuesday"),
    ("remember that my dog is Rex", "My dog is Rex"),
    ("remember to water the plants on Fridays", "Water the plants"),
    ("from now on, keep volume at 50", "Keep volume at 50"),
    ("from now on always use Chrome", "Always use Chrome"),
    ("new rule: summarize in bullet points", "Summarize in bullet points"),
    ("correction: my city is Spokane", "my city is Spokane"),
    ("don't open Edge, use Chrome", "Prefer Chrome instead of open Edge"),
    ("don't call me sir, call me Jace", "Call the user Jace"),
    ("stop calling me sir", "Never call the user sir"),
    ("I prefer dark mode over light mode", "dark mode over light mode"),
    ("never use Edge for banking", "Never use Edge"),
    ("always summarize research in bullet points", "Always summarize"),
])
def test_detection_patterns(text, expected_fragment):
    detected = detect_correction(text)
    assert detected is not None, text
    if expected_fragment:
        assert expected_fragment.lower() in detected["rule"].lower()
    assert detected["source"] == text


@pytest.mark.parametrize("text", [
    "open Chrome",
    "actually open Chrome",               # command, not a correction
    "actually, what time is it?",         # question
    "actually, I was wondering about lunch",
    "actually never mind",
    "actually, I am going to the store",  # filler, not a durable fact
    "that's wrong",                       # no corrected content
    "no, I meant the other one",          # contextual, not durable
    "no, I meant that file from yesterday",
    "never mind that, open Chrome",
    "remember that time we went fishing",
    "always open Chrome",                 # kept out: habit command vs rule
    "what is the weather today?",
    "show my corrections",                # handled as list, not stored
    "",
])
def test_non_corrections_not_detected(text):
    assert detect_correction(text) is None, text


def test_detection_is_pure(store):
    assert detect_correction("remember that my dog is Rex") is not None
    assert not store.exists()  # detection alone stores nothing


# ---------------------------------------------------------------------------
# Storage + prompt injection
# ---------------------------------------------------------------------------

def test_store_then_prompt_injection(store):
    res = LearnedRulesEngine.handle_correction_command(
        "from now on, keep volume at 50")
    assert res["handled"] and res["success"]
    assert "Stored correction 1" in res["message"]
    assert "Keep volume at 50" in res["message"]

    on_disk = json.loads(store.read_text())
    assert len(on_disk) == 1 and on_disk[0]["active"] is True
    assert on_disk[0]["kind"] == "from_now_on"
    assert on_disk[0]["topic_key"] == "setting:volume"

    prompt = LearnedRulesEngine.get_prompt_injections()
    assert "USER PREFERENCES & LEARNED BEHAVIORAL DIRECTIVES" in prompt
    assert "Keep volume at 50" in prompt
    assert "subordinate to safety" in prompt


def test_prompt_injection_reaches_planner(store):
    from agent.planner import _planner_system_prompt
    LearnedRulesEngine.handle_correction_command("actually, call me Jace")
    assert "Call the user Jace" in _planner_system_prompt()


def test_dedupe_exact_repeat(store):
    LearnedRulesEngine.handle_correction_command("never use Edge")
    res = LearnedRulesEngine.handle_correction_command("Never use Edge.")
    assert res["success"] and "Already stored" in res["message"]
    assert len(LearnedRulesEngine.list_rules()) == 1


def test_credential_shaped_rule_refused(store):
    res = LearnedRulesEngine.add_rule("api_key = abc123")
    assert not res["success"]
    assert LearnedRulesEngine.list_rules() == []


# ---------------------------------------------------------------------------
# Supersede / conflict handling
# ---------------------------------------------------------------------------

def test_newer_value_supersedes_older_same_topic(store):
    LearnedRulesEngine.handle_correction_command(
        "from now on, keep volume at 50")
    res = LearnedRulesEngine.handle_correction_command(
        "actually, keep volume at 30")
    assert res["success"] and "replaces" in res["message"]

    active = LearnedRulesEngine.list_corrections()
    assert [r["rule"] for r in active] == ["Keep volume at 30"]

    everything = LearnedRulesEngine.list_rules()
    old = next(r for r in everything if r["rule"] == "Keep volume at 50")
    assert old["active"] is False
    assert old["superseded_by"] == active[0]["id"]
    assert old["supersede_reason"]
    assert active[0]["supersedes"] == [old["id"]]

    prompt = LearnedRulesEngine.get_prompt_injections()
    assert "Keep volume at 30" in prompt
    assert "Keep volume at 50" not in prompt  # superseded never injected


def test_name_correction_supersedes(store):
    LearnedRulesEngine.handle_correction_command("actually, call me Jason")
    LearnedRulesEngine.handle_correction_command("no, call me Jace".replace(
        "no, call", "actually, call"))
    assert [r["rule"] for r in LearnedRulesEngine.list_corrections()] == [
        "Call the user Jace"]


def test_antonym_directive_supersedes(store):
    LearnedRulesEngine.add_rule("Always use Edge for banking")
    res = LearnedRulesEngine.add_rule("Never use Edge for banking")
    assert res["success"] and len(res["superseded"]) == 1
    assert [r["rule"] for r in LearnedRulesEngine.list_corrections()] == [
        "Never use Edge for banking"]


def test_preference_chain_supersedes(store):
    LearnedRulesEngine.handle_correction_command(
        "I prefer Chrome over Edge")
    LearnedRulesEngine.handle_correction_command(
        "actually, I prefer Firefox over Chrome")
    active = [r["rule"] for r in LearnedRulesEngine.list_corrections()]
    assert active == ["Actually, I prefer Firefox over Chrome"] or \
        active == ["I prefer Firefox over Chrome"]


def test_unrelated_rules_coexist(store):
    LearnedRulesEngine.handle_correction_command("never use Edge")
    LearnedRulesEngine.handle_correction_command(
        "remember that my dog is Rex")
    assert len(LearnedRulesEngine.list_corrections()) == 2


def test_restating_superseded_rule_reactivates_and_supersedes(store):
    LearnedRulesEngine.handle_correction_command(
        "from now on, keep volume at 50")
    LearnedRulesEngine.handle_correction_command(
        "from now on, keep volume at 30")
    LearnedRulesEngine.handle_correction_command(
        "from now on, keep volume at 50")
    assert [r["rule"] for r in LearnedRulesEngine.list_corrections()] == [
        "Keep volume at 50"]
    assert len(LearnedRulesEngine.list_rules()) == 2  # no duplicate row


# ---------------------------------------------------------------------------
# List / review / delete via text command
# ---------------------------------------------------------------------------

def test_show_and_forget_by_number(store):
    LearnedRulesEngine.handle_correction_command("never use Edge")
    LearnedRulesEngine.handle_correction_command(
        "remember that my dog is Rex")

    res = LearnedRulesEngine.handle_correction_command("show my corrections")
    assert res["handled"] and res["action"] == "list" and res["success"]
    assert "1. Never use Edge" in res["message"]
    assert "2. My dog is Rex" in res["message"]

    res = LearnedRulesEngine.handle_correction_command("forget correction 1")
    assert res["success"] and "Never use Edge" in res["message"]
    assert [r["rule"] for r in LearnedRulesEngine.list_corrections()] == [
        "My dog is Rex"]
    assert "Never use Edge" not in LearnedRulesEngine.get_prompt_injections()
    # Deleted means gone from disk, not just deactivated.
    assert all(r["rule"] != "Never use Edge"
               for r in json.loads(store.read_text()))


def test_forget_last_and_missing_number(store):
    LearnedRulesEngine.handle_correction_command("never use Edge")
    res = LearnedRulesEngine.handle_correction_command(
        "forget correction 9")
    assert res["handled"] and not res["success"]
    assert len(LearnedRulesEngine.list_corrections()) == 1

    res = LearnedRulesEngine.handle_correction_command(
        "forget that correction")
    assert res["success"]
    assert LearnedRulesEngine.list_corrections() == []

    res = LearnedRulesEngine.handle_correction_command("show my corrections")
    assert "no stored corrections" in res["message"]


def test_ordinary_utterance_not_handled(store):
    assert LearnedRulesEngine.handle_correction_command("open Chrome") is None
    assert LearnedRulesEngine.handle_correction_command(
        "what time is it?") is None


# ---------------------------------------------------------------------------
# No fake success
# ---------------------------------------------------------------------------

def test_write_failure_is_reported_not_confirmed(tmp_path, monkeypatch):
    blocker = tmp_path / "a_file"
    blocker.write_text("not a directory")
    monkeypatch.setattr(lr, "RULES_FILE", blocker / "learned_rules.json")
    monkeypatch.setattr(lr, "CONFIG_DIR", blocker)

    res = LearnedRulesEngine.handle_correction_command("never use Edge")
    assert res["handled"] and not res["success"]
    assert "could not store" in res["message"].lower()
    assert "Stored correction" not in res["message"]
    assert LearnedRulesEngine.detect_and_learn_conversational_rule(
        "never use Edge") is None


def test_corrupt_store_is_not_clobbered(store):
    store.write_text("{not json")
    res = LearnedRulesEngine.add_rule("Never use Edge")
    assert not res["success"]
    assert store.read_text() == "{not json"  # untouched


def test_delete_write_failure_keeps_rule(store, monkeypatch):
    LearnedRulesEngine.handle_correction_command("never use Edge")
    monkeypatch.setattr(lr.LearnedRulesEngine, "_save_raw",
                        staticmethod(lambda rules: False))
    res = LearnedRulesEngine.delete_correction(1)
    assert not res["success"]
    assert len(LearnedRulesEngine.list_corrections()) == 1


# ---------------------------------------------------------------------------
# Wiring in main.py (shared file — guard the exact integration point)
# ---------------------------------------------------------------------------

def test_main_routes_through_handle_correction_command():
    src = (Path(__file__).parent.parent / "main.py").read_text(
        encoding="utf-8")
    assert "handle_correction_command(text)" in src
    # The old path spoke a confirmation regardless of the write result and
    # double-added rules; both must stay gone.
    assert "I have adapted my behavioral directive" not in src
    # Active rules ride the system prompt assembly.
    assert "get_prompt_injections()" in src
