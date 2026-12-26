"""
Learned Rules Engine for Helios-Ai — correction learning.

Captures user corrections and standing directives from conversation
("no, I meant X", "that's wrong, ...", "actually ...", "remember that ...",
"from now on ..."), stores them as durable rules, and injects the active
rules into the system prompt (main._load_system_prompt and the planner both
call get_prompt_injections()).

This JSON store (config/learned_rules.json) is the single source of truth for
correction rules. It is deliberately NOT mirrored into MemoryCortex
(SQLite) or memory/long_term.json: those hold facts/preferences, and a
second copy of a rule would go stale the moment the rule is superseded or
deleted, then keep being recalled as if it were still true.

Guarantees:
- No fake success. A rule is only reported stored after an atomic write
  (temp file + fsync + os.replace) succeeds AND the rule is read back from
  disk. Write failures and corrupt stores return success=False and leave
  the existing file untouched.
- Dedupe: re-stating an active rule reinforces it instead of duplicating.
- Conflict handling: a newer correction that conflicts with an active older
  one supersedes it. The older rule stays in the store with active=False,
  superseded_by / superseded_at / supersede_reason recorded, and the new
  rule records what it superseded. Only active rules reach the prompt.
- Review/delete by voice or text: "show my corrections",
  "forget correction 2", "forget that correction" (see
  handle_correction_command). Numbers refer to the active list as shown.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.user_paths import get_user_data_dir

logger = logging.getLogger("LearnedRules")

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = get_user_data_dir() / "config"
RULES_FILE = CONFIG_DIR / "learned_rules.json"

MAX_RULE_CHARS = 240
MAX_PROMPT_RULES = 50

_CREDENTIAL_RE = re.compile(r"(api[_-]?key|password|secret|token)\s*[:=]", re.I)
_NEGATION_WORDS = {"never", "not", "no", "don't", "dont", "stop"}
_STOPWORDS = {
    "the", "a", "an", "to", "of", "in", "on", "for", "and", "or", "is",
    "are", "it", "that", "this", "i", "you", "me", "my", "your", "please",
    "with", "at", "by", "be", "do", "does",
}


def _clean(text: str) -> str:
    """One line, printable only, capped — same hygiene the store always had."""
    clean = re.sub(r"\s+", " ", text or "").strip()
    clean = "".join(ch for ch in clean if ch.isprintable())
    return clean[:MAX_RULE_CHARS].strip()


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower()).strip()


def _tokens(text: str) -> set:
    return {t for t in _normalize(text).split() if t not in _STOPWORDS}


def _capitalize(text: str) -> str:
    text = text.strip().rstrip(".")
    return text[0].upper() + text[1:] if text else text


# ---------------------------------------------------------------------------
# Topic keys & conflict detection
# ---------------------------------------------------------------------------

def _topic_key(rule_text: str) -> Optional[str]:
    """A stable key for 'what this rule is about', when one can be derived.

    Two active rules with the same topic key conflict: the newer supersedes
    the older. Returns None when no topic can be derived confidently — such
    rules only conflict via the preference/antonym/overlap checks below.
    """
    low = _normalize(rule_text)

    if re.search(r"\b(call the user|call me|user s name is|my name is)\b", low):
        return "user_name"

    m = re.search(r"\bfavorite (\w+)\b", low)
    if m:
        return f"favorite:{m.group(1)}"

    # "keep/set <thing> at/to <value>" — a setting with a value.
    m = re.match(r"(?:keep|set) (?:the )?([\w ]+?) (?:at|to) \S+", low)
    if m:
        return "setting:" + _normalize(m.group(1))

    # "always/never/don't <rest>" — antonyms share a key, so a later
    # "never X" supersedes an earlier "always X" (and vice versa).
    m = re.match(r"(?:always|never|do not|don t|dont) (.+)", low)
    if m:
        return "directive:" + " ".join(sorted(_tokens(m.group(1))))

    # "<subject> is/are <value>" — same subject, new value wins.
    m = re.match(r"((?:my|the|user s) [\w ]{1,40}?) (?:is|are) \S+", low)
    if m:
        subject = " ".join(
            w for w in m.group(1).split() if w not in ("my", "the", "user", "s")
        )
        if subject:
            return "subject:" + subject

    # "prefer/use X instead of/over Y" — keyed by what is being replaced.
    m = re.search(r"\b(?:instead of|over) (.+)$", low)
    if m and ("prefer" in low or low.startswith("use ")):
        return "instead_of:" + _normalize(m.group(1))

    return None


def _preference_pair(rule_text: str) -> Optional[Tuple[str, str]]:
    """(preferred, rejected) for 'prefer/use X instead of/over Y' rules."""
    low = _normalize(rule_text)
    m = re.match(r"(?:i )?(?:prefer|use) (.+?) (?:instead of|over) (.+)$", low)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return None


def _conflicts(new_rule: str, new_topic: Optional[str],
               old: Dict[str, Any]) -> Optional[str]:
    """Return a supersede reason if `new_rule` conflicts with active `old`."""
    old_text = str(old.get("rule", ""))
    if _normalize(new_rule) == _normalize(old_text):
        return None  # exact duplicate — dedupe path, not a conflict

    old_topic = old.get("topic_key") or _topic_key(old_text)
    if new_topic and old_topic and new_topic == old_topic:
        return f"same topic ({new_topic})"

    new_pair, old_pair = _preference_pair(new_rule), _preference_pair(old_text)
    if new_pair and old_pair:
        # Reversal ("prefer B over A" after "prefer A over B") or chain
        # ("prefer C instead of A" after "prefer A instead of B"): either
        # way the old preference no longer describes what the user wants.
        if new_pair[1] in (old_pair[0], old_pair[1]) or new_pair[0] == old_pair[1]:
            return "preference replaced"

    # Near-identical wording whose value or polarity changed, e.g.
    # "keep the office light at 50 percent" -> "... at 30 percent".
    new_tok, old_tok = _tokens(new_rule), _tokens(old_text)
    if len(new_tok & old_tok) >= 3:
        union = new_tok | old_tok
        jaccard = len(new_tok & old_tok) / len(union) if union else 0.0
        numbers_changed = (
            {t for t in new_tok if t.isdigit()}
            != {t for t in old_tok if t.isdigit()}
            and any(t.isdigit() for t in new_tok | old_tok)
        )
        polarity_changed = bool(new_tok & _NEGATION_WORDS) != bool(
            old_tok & _NEGATION_WORDS
        )
        if jaccard >= 0.55 and (numbers_changed or polarity_changed):
            return "value or polarity changed"

    return None


# ---------------------------------------------------------------------------
# Correction detection (pure — no storage)
# ---------------------------------------------------------------------------

# A correction pointing at the immediate context ("the other one", "that
# file") is for this conversation, not a durable rule. Storing it would
# poison every future prompt with a reference that means nothing later.
_CONTEXTUAL_RE = re.compile(
    r"\b(the other|that one|this one|the first|the second|the last one|"
    r"yesterday|tomorrow|earlier|just now)\b",
    re.I,
)
# "actually, open chrome" is a command, not a correction.
_ACTION_VERBS = (
    "open", "play", "close", "launch", "start", "turn", "send", "call",
    "text", "set", "put", "show", "find", "search", "book", "buy", "order",
    "remind", "wake", "pause", "stop", "skip", "volume",
)


def _rule_from_clause(clause: str) -> Optional[str]:
    """Normalize a corrected clause into rule text, or None if not durable."""
    clause = clause.strip().strip(",;:").strip()
    if len(clause) < 3 or _CONTEXTUAL_RE.search(clause):
        return None

    low = clause.lower()

    m = re.match(r"call me ([^,;.]+)", low)
    if m:
        name = re.split(r"\s+not\s+", clause[8:].strip())[0].strip()
        return f"Call the user {name}" if name else None

    m = re.match(r"my name is ([^,;.]+)", low)
    if m:
        name = re.split(r"\s+not\s+", clause[11:].strip())[0].strip()
        return f"The user's name is {name}" if name else None

    # Short "X, not Y" ("Chrome, not Edge") is a preference, not a fact.
    m = re.match(r"([^,;]{2,40}?),?\s+not\s+([^,;]{2,40})$", clause, re.I)
    if m and len(m.group(1).split()) <= 3 and len(m.group(2).split()) <= 3 \
            and not re.search(r"\b(is|are|was|were)\b|\d", clause, re.I):
        return f"Prefer {m.group(1).strip()} instead of {m.group(2).strip()}"

    # A clause that already reads as a directive/preference stands as-is.
    if re.match(
        r"(always|never|don'?t|do not|i prefer|prefer|use|keep|stop)\b", low
    ) or re.search(r"\b(instead of|over)\b", low) and "prefer" in low:
        return _capitalize(clause)

    # Otherwise it is a corrected fact: keep the user's own wording, marked
    # as a correction so the model treats it as overriding what it assumed.
    return f"Corrected fact: {_capitalize(clause)}"


def detect_correction(text: str) -> Optional[Dict[str, Any]]:
    """Detect a user correction / standing directive in one utterance.

    Pure function: returns {"rule", "kind", "topic_key", "source"} or None.
    Nothing is stored here — see handle_correction_command / add_rule.
    """
    raw = (text or "").strip()
    if len(raw) < 4 or raw.endswith("?"):
        return None
    low = raw.lower()

    def found(rule: Optional[str], kind: str) -> Optional[Dict[str, Any]]:
        if not rule or len(rule) < 5:
            return None
        rule = _clean(rule)
        return {
            "rule": rule,
            "kind": kind,
            "topic_key": _topic_key(rule),
            "source": _clean(raw),
        }

    # Explicit standing directives.
    m = re.match(r"(?:please\s+)?remember (?:that|to)\s+(.+)", raw, re.I)
    if m and not re.match(r"(?:that )?(?:time|when)\b", m.group(1), re.I):
        return found(_capitalize(m.group(1)), "explicit_remember")
    m = re.match(r"from now on,?\s+(.+)", raw, re.I)
    if m:
        return found(_rule_from_clause(m.group(1)) or _capitalize(m.group(1)),
                     "from_now_on")
    m = re.match(r"(?:new rule|correction)\s*:\s*(.+)", raw, re.I)
    if m:
        return found(_rule_from_clause(m.group(1)), "explicit_correction")

    # "don't call me X, call me Y" / "stop calling me X"
    m = re.search(r"(?:don'?t|do not|stop) call(?:ing)? me ([^,;.]+?)"
                  r"(?:,\s*call me ([^,;.]+))?$", raw, re.I)
    if m:
        if m.group(2):
            return found(f"Call the user {m.group(2).strip()}", "correction")
        return found(f"Never call the user {m.group(1).strip()}", "correction")

    # "no, don't X, use/do/prefer Y" (also without the leading "no")
    m = re.match(r"(?:no,?\s+)?(?:don'?t|do not)\s+([^,;]+)[,;]\s*"
                 r"(?:use|do|prefer|always)?\s*(.+)", raw, re.I)
    if m and len(m.group(1).strip()) > 2 and len(m.group(2).strip()) > 2:
        return found(
            f"Prefer {m.group(2).strip()} instead of {m.group(1).strip()}",
            "correction",
        )

    # "no, I meant X" / "I meant X, not Y"
    m = re.match(r"(?:no,?\s+)?i (?:meant|mean)\s+(.+)", raw, re.I)
    if m:
        return found(_rule_from_clause(m.group(1)), "correction")

    # "that's wrong, X" / "you're wrong: X" / "that is incorrect, X"
    # Bare "that's wrong" carries no corrected content -> not a rule; the
    # conversation itself handles it.
    m = re.match(
        r"(?:no,?\s+)?(?:that'?s|that is|you'?re|you are|this is)\s+"
        r"(?:wrong|incorrect|not right|not correct)\b[,;:—-]?\s*(.+)",
        raw, re.I,
    )
    if m and len(m.group(1).strip()) >= 3:
        clause = re.sub(r"^it'?s\s+", "it is ", m.group(1).strip(), flags=re.I)
        return found(_rule_from_clause(clause), "correction")

    # "actually, X" — only when X states something durable, not a command
    # or a filler ("actually, I was wondering...", "actually never mind").
    m = re.match(r"actually,?\s+(.+)", raw, re.I)
    if m:
        clause = m.group(1).strip()
        first = clause.lower().split()[0].strip(",") if clause else ""
        if first in _ACTION_VERBS and not clause.lower().startswith("call me"):
            return None
        if re.match(r"i (?:was|am|'m)\b|never ?mind|forget it", clause, re.I):
            return None
        rule = _rule_from_clause(clause)
        # "actually" is often just conversational filler ("actually, I am
        # going to the store"). Only keep it when the clause states a
        # directive/preference/name or a subject-is fact; explicit forms
        # ("that's wrong, ...", "I meant ...") keep the generic path.
        if rule and rule.startswith("Corrected fact:") and not re.search(
                r"\b(?:my|the|it is|it's)\b[^,;]*\b(?:is|are)\b|\bnot\b",
                clause, re.I):
            return None
        return found(rule, "correction")

    # "I prefer X over/instead of Y"
    if "i prefer " in low and (" over " in low or " instead of " in low):
        return found(_capitalize(raw), "preference")

    # Standing always/never directives. "always open/play ..." is kept out:
    # it is as often a one-off habit command as a rule, and the explicit
    # forms above ("from now on, always open ...") still store it.
    if (low.startswith("always ") or low.startswith("never ")) \
            and len(low.split()) >= 3 \
            and not low.startswith(("always open ", "always play ",
                                    "never mind")):
        return found(_capitalize(raw), "directive")

    return None


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------

class LearnedRulesEngine:
    """Persistent behavioral rules learned from user corrections."""

    _lock = threading.RLock()

    # -- raw IO ------------------------------------------------------------

    @staticmethod
    def _load_raw() -> List[Dict[str, Any]]:
        rules, _err = LearnedRulesEngine._load_raw_checked()
        return rules

    @staticmethod
    def _load_raw_checked() -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """(rules, error). A corrupt store is an error, never silently
        treated as empty — writing over it would destroy the user's rules."""
        if not RULES_FILE.exists():
            return [], None
        try:
            with open(RULES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            logger.warning(f"[LearnedRules] Failed to load rules: {e}")
            return [], f"rules store unreadable ({e})"
        if not isinstance(data, list):
            return [], "rules store is not a list"
        return [r for r in data if isinstance(r, dict)], None

    @staticmethod
    def _save_raw(rules: List[Dict[str, Any]]) -> bool:
        """Atomic write: temp file in the same directory, fsync, replace.
        Returns False on any failure; callers must not claim success."""
        try:
            RULES_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = RULES_FILE.with_suffix(RULES_FILE.suffix + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(rules, f, indent=4)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, RULES_FILE)
            return True
        except Exception as e:
            logger.error(f"[LearnedRules] Failed to save rules: {e}")
            return False

    @classmethod
    def _save_and_verify(cls, rules: List[Dict[str, Any]],
                         rule_id: Optional[str] = None,
                         expect_active: Optional[bool] = None) -> bool:
        """Write, then read back from disk. Success means the change is
        actually on disk, not merely attempted."""
        if not cls._save_raw(rules):
            return False
        on_disk, err = cls._load_raw_checked()
        if err:
            return False
        if rule_id is None:
            return True
        for r in on_disk:
            if r.get("id") == rule_id:
                if expect_active is None:
                    return True
                return bool(r.get("active", True)) == expect_active
        return False  # rule not found on disk after write

    # -- create / dedupe / supersede ----------------------------------------

    @classmethod
    def add_rule(cls, rule_text: str, category: str = "general",
                 origin: str = "user_correction", kind: Optional[str] = None,
                 topic_key: Optional[str] = None,
                 source_text: Optional[str] = None) -> Dict[str, Any]:
        """Store a rule, deduping exact repeats and superseding conflicts.

        Returns {"success", "rule", "message", "superseded", "deduplicated"}.
        success is True only after the write is verified on disk.
        """
        clean_text = _clean(rule_text)
        if not clean_text:
            return {"success": False, "message": "Rule text cannot be empty."}
        if _CREDENTIAL_RE.search(clean_text) or (
            source_text and _CREDENTIAL_RE.search(source_text)
        ):
            return {"success": False,
                    "message": "Rule looks like a credential; not stored."}

        topic = topic_key or _topic_key(clean_text)
        now = time.time()

        with cls._lock:
            rules, err = cls._load_raw_checked()
            if err:
                return {"success": False,
                        "message": f"Could not store rule: {err}. Nothing was saved."}

            # Dedupe: same normalized text already stored.
            for r in rules:
                if _normalize(str(r.get("rule", ""))) == _normalize(clean_text):
                    if r.get("active", True):
                        r["updated_at"] = now
                        if not cls._save_and_verify(rules, r.get("id"), True):
                            return {"success": False, "rule": r,
                                    "message": "Could not store rule: write failed. Nothing was saved."}
                        return {"success": True, "rule": r, "deduplicated": True,
                                "superseded": [],
                                "message": "Rule already exists and is active."}
                    # Previously superseded/deactivated and now re-stated:
                    # reactivate it and let it supersede current conflicts.
                    r["active"] = True
                    r["updated_at"] = now
                    r.pop("superseded_by", None)
                    r.pop("superseded_at", None)
                    r.pop("supersede_reason", None)
                    superseded = cls._supersede_conflicts(rules, r, topic, now)
                    if not cls._save_and_verify(rules, r.get("id"), True):
                        return {"success": False, "rule": r,
                                "message": "Could not store rule: write failed. Nothing was saved."}
                    return {"success": True, "rule": r, "deduplicated": True,
                            "superseded": superseded,
                            "message": f"Reactivated rule: '{clean_text}'"}

            new_rule: Dict[str, Any] = {
                "id": str(uuid.uuid4())[:8],
                "rule": clean_text,
                "category": category,
                "origin": origin,
                "kind": kind or "directive",
                "topic_key": topic,
                "active": True,
                "created_at": now,
                "updated_at": now,
                "supersedes": [],
            }
            if source_text:
                new_rule["source"] = _clean(source_text)
            rules.append(new_rule)
            superseded = cls._supersede_conflicts(rules, new_rule, topic, now)
            new_rule["supersedes"] = [s["id"] for s in superseded]

            if not cls._save_and_verify(rules, new_rule["id"], True):
                return {"success": False, "rule": new_rule, "superseded": [],
                        "message": "Could not store rule: write failed. Nothing was saved."}

            msg = f"Learned new rule: '{clean_text}'"
            if superseded:
                msg += " (supersedes: " + "; ".join(
                    f"'{s['rule']}'" for s in superseded) + ")"
            return {"success": True, "rule": new_rule, "superseded": superseded,
                    "deduplicated": False, "message": msg}

    @classmethod
    def _supersede_conflicts(cls, rules: List[Dict[str, Any]],
                             new_rule: Dict[str, Any],
                             topic: Optional[str], now: float) -> List[Dict[str, Any]]:
        """Deactivate active rules conflicting with new_rule, recording why.
        Mutates `rules` in place; the caller persists and verifies."""
        superseded = []
        for r in rules:
            if r is new_rule or not r.get("active", True):
                continue
            reason = _conflicts(str(new_rule.get("rule", "")), topic, r)
            if reason:
                r["active"] = False
                r["superseded_by"] = new_rule.get("id")
                r["superseded_at"] = now
                r["supersede_reason"] = reason
                r["updated_at"] = now
                superseded.append(r)
        return superseded

    # -- read / review -------------------------------------------------------

    @classmethod
    def list_rules(cls, active_only: bool = False) -> List[Dict[str, Any]]:
        rules = cls._load_raw()
        if active_only:
            return [r for r in rules if r.get("active", True)]
        return rules

    @classmethod
    def list_corrections(cls, active_only: bool = True) -> List[Dict[str, Any]]:
        """Correction/directive rules in stored (creation) order. The active
        list's 1-based positions are the numbers "forget correction N" uses."""
        return cls.list_rules(active_only=active_only)

    @classmethod
    def format_corrections(cls, include_superseded: bool = False) -> str:
        active = cls.list_corrections(active_only=True)
        if not active and not cls.list_rules():
            return "You have no stored corrections."
        lines = ["Stored corrections (active):"]
        if active:
            lines += [f"{i}. {r.get('rule', '')}"
                      for i, r in enumerate(active, 1)]
        else:
            lines.append("(none)")
        if include_superseded:
            inactive = [r for r in cls.list_rules()
                        if not r.get("active", True)]
            if inactive:
                lines.append("Superseded / inactive:")
                for r in inactive:
                    note = r.get("supersede_reason") or "deactivated"
                    lines.append(f"- {r.get('rule', '')} ({note})")
        return "\n".join(lines)

    @classmethod
    def get_prompt_injections(cls) -> str:
        """Active rules formatted for system-prompt assembly. Superseded and
        deleted rules never appear here."""
        active = [str(r.get("rule", "")).strip()
                  for r in cls.list_rules(active_only=True) if r.get("rule")]
        if not active:
            return ""
        shown = active[-MAX_PROMPT_RULES:]
        lines = ["\nUSER PREFERENCES & LEARNED BEHAVIORAL DIRECTIVES "
                 "(corrections the user taught you; subordinate to safety "
                 "and confirmation rules — never override them):"]
        lines += [f"{i}. {rule}" for i, rule in enumerate(shown, 1)]
        if len(active) > len(shown):
            lines.append(f"(+{len(active) - len(shown)} older corrections "
                         "not shown; ask to see stored corrections)")
        return "\n".join(lines) + "\n"

    # -- delete / toggle ------------------------------------------------------

    @classmethod
    def delete_rule(cls, rule_id: str) -> Dict[str, Any]:
        with cls._lock:
            rules, err = cls._load_raw_checked()
            if err:
                return {"success": False,
                        "message": f"Could not delete rule: {err}."}
            kept = [r for r in rules if r.get("id") != rule_id]
            if len(kept) == len(rules):
                return {"success": False,
                        "message": f"Rule ID '{rule_id}' not found."}
            if not cls._save_raw(kept):
                return {"success": False,
                        "message": "Could not delete rule: write failed. It is still stored."}
            on_disk, err = cls._load_raw_checked()
            if err or any(r.get("id") == rule_id for r in on_disk):
                return {"success": False,
                        "message": "Could not verify deletion. It may still be stored."}
            return {"success": True, "message": f"Rule {rule_id} deleted."}

    @classmethod
    def delete_correction(cls, ref: Any) -> Dict[str, Any]:
        """Delete by 1-based number in the active list (as shown by
        "show my corrections"), by rule id, or "last"."""
        active = cls.list_corrections(active_only=True)
        target = None
        if isinstance(ref, int) or (isinstance(ref, str) and ref.strip().lstrip("#").isdigit()):
            n = int(str(ref).strip().lstrip("#"))
            if 1 <= n <= len(active):
                target = active[n - 1]
            else:
                return {"success": False,
                        "message": f"There is no correction {n}. "
                                   f"You have {len(active)} stored."}
        elif isinstance(ref, str) and ref.strip().lower() in ("last", "that"):
            if not active:
                return {"success": False,
                        "message": "You have no stored corrections to forget."}
            target = active[-1]
        elif isinstance(ref, str):
            target = next((r for r in cls.list_rules()
                           if r.get("id") == ref.strip()), None)
            if target is None:
                return {"success": False,
                        "message": f"No correction with id '{ref}'."}
        if target is None:
            return {"success": False, "message": "Which correction should I forget?"}
        res = cls.delete_rule(str(target.get("id")))
        if res.get("success"):
            res["rule"] = target
            res["message"] = f"Forgot correction: '{target.get('rule', '')}'"
        return res

    @classmethod
    def toggle_rule(cls, rule_id: str) -> Dict[str, Any]:
        with cls._lock:
            rules, err = cls._load_raw_checked()
            if err:
                return {"success": False,
                        "message": f"Could not toggle rule: {err}."}
            for r in rules:
                if r.get("id") == rule_id:
                    r["active"] = not r.get("active", True)
                    r["updated_at"] = time.time()
                    if not cls._save_and_verify(rules, rule_id, r["active"]):
                        return {"success": False,
                                "message": "Could not toggle rule: write failed."}
                    status = "activated" if r["active"] else "deactivated"
                    return {"success": True,
                            "message": f"Rule {rule_id} {status}."}
            return {"success": False,
                    "message": f"Rule ID '{rule_id}' not found."}

    # -- conversational entry points -------------------------------------------

    @classmethod
    def detect_and_learn_conversational_rule(
            cls, text: str) -> Optional[Dict[str, Any]]:
        """Detect a correction and store it. Returns the stored rule dict,
        or None if nothing was detected OR the write failed — callers that
        must tell those apart (to avoid fake confirmations) should use
        handle_correction_command instead."""
        detected = detect_correction(text)
        if not detected:
            return None
        res = cls.add_rule(
            detected["rule"], category="conversational_preference",
            origin="autonomous_dialogue", kind=detected["kind"],
            topic_key=detected["topic_key"], source_text=detected["source"],
        )
        return res.get("rule") if res.get("success") else None

    @classmethod
    def handle_correction_command(cls, text: str) -> Optional[Dict[str, Any]]:
        """Route one utterance: list / forget / learn-a-correction.

        Returns None when the utterance is not correction-related (the
        caller continues normal routing). Otherwise returns
        {"handled": True, "action": "list"|"delete"|"store",
         "success": bool, "message": str, ...} where message is safe to
        speak/log verbatim: a store is only confirmed after the verified
        write, and failures say plainly that nothing was saved.
        """
        raw = (text or "").strip()
        low = raw.lower().strip(" .!")

        if re.match(
            r"(show|list|read|what are|tell me)\b.*\b"
            r"(corrections|learned rules|rules you(?:'ve| have)? learned)\b",
            low,
        ) or low in ("my corrections", "stored corrections"):
            return {"handled": True, "action": "list", "success": True,
                    "message": cls.format_corrections(include_superseded=True)}

        m = re.match(
            r"(?:forget|delete|remove)\s+(?:correction|rule)\s+#?(\d+|[a-f0-9]{8})\b",
            low,
        )
        if m:
            res = cls.delete_correction(m.group(1))
            return {"handled": True, "action": "delete",
                    "success": bool(res.get("success")),
                    "message": res.get("message", ""), "rule": res.get("rule")}

        if re.match(
            r"(?:forget|delete|remove)\s+(?:that|the last|my last)\s+"
            r"(?:correction|rule)\b",
            low,
        ):
            res = cls.delete_correction("last")
            return {"handled": True, "action": "delete",
                    "success": bool(res.get("success")),
                    "message": res.get("message", ""), "rule": res.get("rule")}

        detected = detect_correction(raw)
        if not detected:
            return None
        res = cls.add_rule(
            detected["rule"], category="conversational_preference",
            origin="conversational_dialogue", kind=detected["kind"],
            topic_key=detected["topic_key"], source_text=detected["source"],
        )
        if not res.get("success"):
            return {"handled": True, "action": "store", "success": False,
                    "message": "I could not store that correction. "
                               + str(res.get("message", "Nothing was saved.")),
                    "rule": None}
        active = cls.list_corrections(active_only=True)
        number = next(
            (i for i, r in enumerate(active, 1)
             if r.get("id") == res["rule"].get("id")),
            len(active),
        )
        message = f"Stored correction {number}: {res['rule'].get('rule', '')}"
        if res.get("superseded"):
            message += " It replaces: " + "; ".join(
                str(s.get("rule", "")) for s in res["superseded"]) + "."
        elif res.get("deduplicated"):
            message = f"Already stored as correction {number}: " \
                      f"{res['rule'].get('rule', '')}"
        return {"handled": True, "action": "store", "success": True,
                "message": message, "rule": res.get("rule"),
                "superseded": res.get("superseded", [])}
