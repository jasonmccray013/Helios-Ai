"""
core/barge_in.py — barge-in (voice interruption) state machine.

Pure logic, no audio hardware, no Qt, no network: callers feed it events
(playback started, a microphone frame was classified, playback ended) and it
decides whether the user is interrupting and what happens to the response
that was being spoken. That makes the whole policy unit-testable with
simulated audio events; the hardware paths in main.py / live_voice_engine.py
only translate real frames into these events and act on the decision.

Policy
------
* User speech during SPEAKING (confirmed by the caller's echo guard, above an
  energy floor, after a short onset grace so speaker transients at the very
  start of a reply cannot self-trigger) interrupts: state -> LISTENING, the
  generation counter advances so residual audio from the interrupted turn can
  be recognised and dropped, and the interrupted response is recorded.
* Echo / self-trigger guard lives in core.echo.EchoGuard (content
  subtraction + learned room gain). This module adds the energy floor, the
  onset grace, and a consecutive-frame confirmation on top. There is no true
  acoustic echo cancellation (AEC) here: if the room is loud/reverberant the
  echo guard reports itself unreliable and demands more evidence rather than
  interrupting at random. Headphones, or an OS/driver AEC mic, remain the
  reliable setup — see SUMMARY notes.
* An interrupted response is never silently lost and never auto-replayed
  over the user: it is recorded in `history` (what text/transcript had been
  produced, how long it had been playing, why it stopped). Responses the
  caller marked `resumable` (explicit announcements with known text) are
  additionally placed on `pending_queue` for the caller to re-deliver later
  if it still matters; live model turns are cancelled, not queued, because
  the server turn is discarded.
* Settings: `barge_in_enabled` (bool, default True) and
  `barge_in_sensitivity` (0.0–1.0, default 0.5) in app_settings.json.
  Sensitivity moves the energy floor, onset grace, confirmation frames, and
  (via EchoGuard.set_sensitivity) the echo-residual threshold. Turning it
  off disables *voice* barge-in only; an explicit/manual interrupt
  (force=True) still works.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional

SETTING_ENABLED = "barge_in_enabled"
SETTING_SENSITIVITY = "barge_in_sensitivity"

# State names deliberately match the strings main.py / ui.py / the live voice
# engine already use for the orb glow, so a transition here maps 1:1 onto
# ui.set_state(...) with no translation table.
IDLE = "IDLE"
LISTENING = "LISTENING"
SPEAKING = "SPEAKING"
INTERRUPTED = "INTERRUPTED"


def _clamp01(value: Any, default: float = 0.5) -> float:
    try:
        return min(1.0, max(0.0, float(value)))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class BargeInSettings:
    enabled: bool = True
    sensitivity: float = 0.5

    @classmethod
    def from_mapping(cls, data: Optional[Dict[str, Any]]) -> "BargeInSettings":
        data = data or {}
        return cls(
            enabled=bool(data.get(SETTING_ENABLED, True)),
            sensitivity=_clamp01(data.get(SETTING_SENSITIVITY, 0.5)),
        )

    def to_mapping(self) -> Dict[str, Any]:
        return {
            SETTING_ENABLED: bool(self.enabled),
            SETTING_SENSITIVITY: round(float(self.sensitivity), 3),
        }

    # Derived thresholds. Mic level is int16 RMS (0..32767), the unit the
    # mic callback already computes. Defaults reproduce the previous
    # hard-coded behaviour at sensitivity 0.5 (~400 RMS floor, 250 ms grace).
    @property
    def min_mic_rms(self) -> float:
        """Energy floor: quieter than this is never an interruption."""
        return 650.0 - 500.0 * self.sensitivity          # 650 .. 150

    @property
    def onset_grace_s(self) -> float:
        """Ignore candidates this long after speech starts (transients)."""
        return 0.35 - 0.20 * self.sensitivity            # 0.35 .. 0.15

    @property
    def confirm_frames(self) -> int:
        """Consecutive candidate frames required. The echo guard has already
        demanded its own sustained evidence before calling a frame user
        speech, so this is a second, cheap confirmation — 2 frames at low
        sensitivity, 1 otherwise, to keep cut-off prompt."""
        return 2 if self.sensitivity < 0.34 else 1


@dataclass
class ResponseRecord:
    """One spoken response, completed or interrupted."""
    response_id: int
    text: str = ""                 # known text / accumulated transcript
    source: str = ""               # e.g. "gemini_live", "speak", "tts"
    resumable: bool = False
    started_at: float = 0.0
    ended_at: Optional[float] = None
    interrupted: bool = False
    interrupt_source: str = ""     # e.g. "pc_mic", "browser_ws", "manual"
    interrupt_reason: str = ""
    discarded_chunks: int = 0      # queued audio chunks dropped on interrupt
    disposition: str = "playing"   # playing|completed|cancelled|queued

    @property
    def played_s(self) -> float:
        end = self.ended_at if self.ended_at is not None else time.monotonic()
        return max(0.0, end - self.started_at)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "response_id": self.response_id,
            "text": self.text,
            "source": self.source,
            "interrupted": self.interrupted,
            "interrupt_source": self.interrupt_source,
            "interrupt_reason": self.interrupt_reason,
            "discarded_chunks": self.discarded_chunks,
            "disposition": self.disposition,
            "played_s": round(self.played_s, 3),
        }


@dataclass(frozen=True)
class BargeInDecision:
    action: str                    # interrupt|none
    reason: str                    # machine-readable why
    record: Optional[ResponseRecord] = None

    @property
    def should_interrupt(self) -> bool:
        return self.action == "interrupt"


class BargeInController:
    """Thread-safe state machine. All `now` values are monotonic seconds;
    injectable so tests simulate time without sleeping."""

    def __init__(self, settings: Optional[BargeInSettings] = None,
                 history_size: int = 20):
        self._lock = threading.Lock()
        self._settings = settings or BargeInSettings()
        self._state = LISTENING
        self._generation = 0
        self._next_id = 1
        self._current: Optional[ResponseRecord] = None
        self._candidate_frames = 0
        self.history: Deque[ResponseRecord] = deque(maxlen=history_size)
        self.pending_queue: List[ResponseRecord] = []

    # ── settings / state ─────────────────────────────────────────────────
    @property
    def settings(self) -> BargeInSettings:
        with self._lock:
            return self._settings

    def update_settings(self, settings: BargeInSettings) -> None:
        with self._lock:
            self._settings = settings
            self._candidate_frames = 0

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def generation(self) -> int:
        """Advances on every interrupt and every new response. Playback code
        captures it before writing a chunk and drops the chunk if it moved."""
        with self._lock:
            return self._generation

    def is_current(self, generation: int) -> bool:
        return generation == self.generation

    @property
    def current_response(self) -> Optional[ResponseRecord]:
        with self._lock:
            return self._current

    # ── playback lifecycle ───────────────────────────────────────────────
    def begin_response(self, text: str = "", source: str = "",
                       resumable: bool = False,
                       now: Optional[float] = None) -> ResponseRecord:
        now = time.monotonic() if now is None else now
        with self._lock:
            if self._current is not None and self._state == SPEAKING:
                # Same turn still playing (e.g. set_speaking re-entry or a
                # transcript arriving): keep the existing record.
                if text and not self._current.text:
                    self._current.text = text
                return self._current
            record = ResponseRecord(
                response_id=self._next_id, text=text or "", source=source,
                resumable=bool(resumable), started_at=now,
            )
            self._next_id += 1
            self._current = record
            self._state = SPEAKING
            self._candidate_frames = 0
            self._generation += 1
            return record

    def note_transcript(self, text: str) -> None:
        """Accumulated model transcript for the response being spoken."""
        if not text:
            return
        with self._lock:
            if self._current is not None:
                self._current.text = text

    def end_response(self, now: Optional[float] = None) -> Optional[ResponseRecord]:
        """Playback finished normally. No-op if already interrupted."""
        now = time.monotonic() if now is None else now
        with self._lock:
            record, self._current = self._current, None
            self._candidate_frames = 0
            if self._state == SPEAKING:
                self._state = LISTENING
            if record is None:
                return None
            record.ended_at = now
            record.disposition = "completed"
            self.history.append(record)
            return record

    # ── interruption ─────────────────────────────────────────────────────
    def interrupt(self, source: str = "voice", reason: str = "user_speech",
                  discarded_chunks: int = 0, force: bool = False,
                  now: Optional[float] = None) -> Optional[ResponseRecord]:
        """Stop the current response and go to LISTENING.

        Returns the interrupted record, or None if there was nothing to
        interrupt (or voice barge-in is disabled and force is False).
        """
        now = time.monotonic() if now is None else now
        with self._lock:
            if not force and not self._settings.enabled:
                return None
            if self._current is None and self._state != SPEAKING:
                return None
            record = self._current
            if record is None:  # speaking flag set without a record
                record = ResponseRecord(response_id=self._next_id,
                                        started_at=now)
                self._next_id += 1
            self._current = None
            self._candidate_frames = 0
            self._state = LISTENING
            self._generation += 1
            record.ended_at = now
            record.interrupted = True
            record.interrupt_source = source
            record.interrupt_reason = reason
            record.discarded_chunks = int(discarded_chunks or 0)
            if record.resumable and record.text:
                record.disposition = "queued"
                self.pending_queue.append(record)
            else:
                record.disposition = "cancelled"
            self.history.append(record)
            return record

    def note_discarded(self, record: Optional[ResponseRecord], chunks: int) -> None:
        """Caller drained its audio queue after interrupt(); record how much
        queued audio was thrown away."""
        if record is not None and chunks:
            with self._lock:
                record.discarded_chunks += int(chunks)

    def pop_queued(self) -> Optional[ResponseRecord]:
        with self._lock:
            return self.pending_queue.pop(0) if self.pending_queue else None

    # ── microphone frames ────────────────────────────────────────────────
    def on_mic_frame(self, *, mic_rms: float, echo_user_speech: bool,
                     source: str = "pc_mic",
                     now: Optional[float] = None) -> BargeInDecision:
        """Classify one mic frame captured while (possibly) speaking.

        `echo_user_speech` is the echo guard's verdict for this frame
        (True = a voice that is not our own output). Silence and our own
        echo both arrive as False and never interrupt.
        """
        now = time.monotonic() if now is None else now
        with self._lock:
            settings = self._settings
            state = self._state
            current = self._current
        if state != SPEAKING or current is None:
            return BargeInDecision("none", "not_speaking")
        if not settings.enabled:
            return BargeInDecision("none", "disabled")
        if now - current.started_at < settings.onset_grace_s:
            return BargeInDecision("none", "onset_grace")
        if mic_rms < settings.min_mic_rms:
            with self._lock:
                self._candidate_frames = 0
            return BargeInDecision("none", "below_energy_floor")
        if not echo_user_speech:
            with self._lock:
                self._candidate_frames = 0
            return BargeInDecision("none", "echo_or_silence")
        with self._lock:
            self._candidate_frames += 1
            confirmed = self._candidate_frames >= settings.confirm_frames
        if not confirmed:
            return BargeInDecision("none", "confirming")
        record = self.interrupt(source=source, reason="user_speech", now=now)
        if record is None:
            return BargeInDecision("none", "not_speaking")
        return BargeInDecision("interrupt", "user_speech", record)
