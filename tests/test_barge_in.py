"""Barge-in state machine tests — simulated audio events, no hardware.

Covers: speech during playback interrupts and records what was cut off,
silence and self-echo do not, onset grace, energy floor, toggle off,
sensitivity, resumable queueing, generation/residual guard, EchoGuard
self-echo vs distinct voice on synthetic PCM, and LiveVoiceEngine
interruption (queue drain, state, record, disabled toggle, manual force).

Hardware/mic/speaker proof is NOT established by these tests.
"""
import asyncio
import unittest

import numpy as np

from core.barge_in import (
    LISTENING, SPEAKING, BargeInController, BargeInSettings,
)
from core.echo import EchoGuard


def speaking_controller(settings=None, text="Here is the long answer you asked for.",
                        resumable=False, t0=100.0):
    c = BargeInController(settings or BargeInSettings())
    c.begin_response(text=text, source="gemini_live", resumable=resumable, now=t0)
    return c


class TestBargeInController(unittest.TestCase):
    def test_speech_during_playback_interrupts_and_records(self):
        c = speaking_controller()
        gen = c.generation
        d = c.on_mic_frame(mic_rms=1200, echo_user_speech=True, now=101.0)
        self.assertTrue(d.should_interrupt)
        self.assertEqual(c.state, LISTENING)
        self.assertNotEqual(c.generation, gen)          # residual guard moved
        self.assertFalse(c.is_current(gen))
        rec = d.record
        self.assertTrue(rec.interrupted)
        self.assertEqual(rec.text, "Here is the long answer you asked for.")
        self.assertEqual(rec.disposition, "cancelled")  # live turn: not replayed
        self.assertEqual(rec.interrupt_source, "pc_mic")
        self.assertAlmostEqual(rec.played_s, 1.0)
        self.assertEqual(list(c.history), [rec])
        self.assertIsNone(c.current_response)

    def test_silence_during_playback_does_not_interrupt(self):
        c = speaking_controller()
        for i in range(20):
            d = c.on_mic_frame(mic_rms=30, echo_user_speech=False, now=101.0 + i * 0.064)
            self.assertFalse(d.should_interrupt)
        self.assertEqual(c.state, SPEAKING)

    def test_self_echo_level_does_not_interrupt(self):
        # Loud mic, but echo guard says it is our own voice coming back.
        c = speaking_controller()
        for i in range(20):
            d = c.on_mic_frame(mic_rms=4000, echo_user_speech=False, now=101.0 + i * 0.064)
            self.assertEqual(d.reason, "echo_or_silence")
        self.assertEqual(c.state, SPEAKING)
        self.assertEqual(len(c.history), 0)

    def test_quiet_voice_below_energy_floor_does_not_interrupt(self):
        c = speaking_controller()  # default floor 400 RMS
        d = c.on_mic_frame(mic_rms=200, echo_user_speech=True, now=101.0)
        self.assertEqual(d.reason, "below_energy_floor")
        self.assertEqual(c.state, SPEAKING)

    def test_onset_grace_blocks_speaker_transient(self):
        c = speaking_controller(t0=100.0)  # grace 0.25 s at sensitivity 0.5
        d = c.on_mic_frame(mic_rms=3000, echo_user_speech=True, now=100.1)
        self.assertEqual(d.reason, "onset_grace")
        d = c.on_mic_frame(mic_rms=3000, echo_user_speech=True, now=100.4)
        self.assertTrue(d.should_interrupt)

    def test_toggle_off_blocks_voice_but_not_manual(self):
        c = speaking_controller(BargeInSettings(enabled=False))
        d = c.on_mic_frame(mic_rms=3000, echo_user_speech=True, now=101.0)
        self.assertEqual(d.reason, "disabled")
        self.assertEqual(c.state, SPEAKING)
        self.assertIsNone(c.interrupt(source="pc_mic"))       # voice: gated
        rec = c.interrupt(source="manual", force=True, now=102.0)
        self.assertIsNotNone(rec)
        self.assertEqual(c.state, LISTENING)

    def test_sensitivity_moves_floor_and_confirmation(self):
        low = BargeInSettings(sensitivity=0.0)
        high = BargeInSettings(sensitivity=1.0)
        self.assertGreater(low.min_mic_rms, high.min_mic_rms)
        self.assertGreater(low.onset_grace_s, high.onset_grace_s)
        self.assertEqual(low.confirm_frames, 2)
        self.assertEqual(high.confirm_frames, 1)
        # RMS 300: below low floor, above high floor.
        c = speaking_controller(low)
        self.assertFalse(c.on_mic_frame(mic_rms=300, echo_user_speech=True, now=101.0).should_interrupt)
        c = speaking_controller(high)
        self.assertTrue(c.on_mic_frame(mic_rms=300, echo_user_speech=True, now=101.0).should_interrupt)
        # Low sensitivity needs 2 consecutive candidate frames at high RMS.
        c = speaking_controller(low)
        self.assertEqual(c.on_mic_frame(mic_rms=2000, echo_user_speech=True, now=101.0).reason,
                         "confirming")
        # A non-candidate frame resets confirmation.
        c.on_mic_frame(mic_rms=2000, echo_user_speech=False, now=101.1)
        self.assertEqual(c.on_mic_frame(mic_rms=2000, echo_user_speech=True, now=101.2).reason,
                         "confirming")
        self.assertTrue(c.on_mic_frame(mic_rms=2000, echo_user_speech=True, now=101.3).should_interrupt)

    def test_settings_from_mapping_clamps(self):
        s = BargeInSettings.from_mapping({"barge_in_enabled": False,
                                          "barge_in_sensitivity": 7})
        self.assertFalse(s.enabled)
        self.assertEqual(s.sensitivity, 1.0)
        self.assertEqual(BargeInSettings.from_mapping(None), BargeInSettings())
        self.assertEqual(BargeInSettings.from_mapping({"barge_in_sensitivity": "x"}).sensitivity, 0.5)

    def test_resumable_announcement_is_queued_not_lost(self):
        c = speaking_controller(text="Reminder: your meeting starts in five minutes.",
                                resumable=True)
        d = c.on_mic_frame(mic_rms=1500, echo_user_speech=True, now=101.0)
        self.assertEqual(d.record.disposition, "queued")
        queued = c.pop_queued()
        self.assertIs(queued, d.record)
        self.assertIsNone(c.pop_queued())

    def test_transcript_is_recorded_on_interrupt(self):
        c = speaking_controller(text="")
        c.note_transcript("The capital of France is Par")
        d = c.on_mic_frame(mic_rms=1500, echo_user_speech=True, now=101.0)
        self.assertEqual(d.record.text, "The capital of France is Par")

    def test_normal_completion_and_no_double_interrupt(self):
        c = speaking_controller()
        rec = c.end_response(now=103.0)
        self.assertEqual(rec.disposition, "completed")
        self.assertFalse(rec.interrupted)
        self.assertEqual(c.state, LISTENING)
        self.assertIsNone(c.interrupt(force=True, now=104.0))
        d = c.on_mic_frame(mic_rms=3000, echo_user_speech=True, now=104.0)
        self.assertEqual(d.reason, "not_speaking")

    def test_discarded_chunks_recorded(self):
        c = speaking_controller()
        rec = c.interrupt(source="browser_ws", force=True, now=101.0)
        c.note_discarded(rec, 7)
        self.assertEqual(rec.as_dict()["discarded_chunks"], 7)


def _tone(freq, sr, seconds=0.064, amp=8000, seed=0):
    rng = np.random.default_rng(seed)
    t = np.arange(int(sr * seconds)) / sr
    # A few harmonics + noise: speech-like enough for band energies.
    x = (np.sin(2 * np.pi * freq * t) + 0.6 * np.sin(2 * np.pi * freq * 2.7 * t)
         + 0.3 * np.sin(2 * np.pi * freq * 4.9 * t))
    x = x / np.max(np.abs(x)) * amp + rng.normal(0, amp * 0.02, len(t))
    return x.astype(np.int16)


def _rms_norm(pcm):
    return float(np.sqrt(np.mean(np.square(pcm.astype(np.float32))))) / 32767.0


class TestEchoGuardSelfTrigger(unittest.TestCase):
    """Synthetic PCM: our own output returning via speakers must not
    interrupt; a spectrally distinct voice over it must."""

    def _warmed_guard(self):
        guard = EchoGuard(sensitivity=0.5)
        t = 0.0
        for i in range(40):  # ~2.5 s of our speech + its echo
            out = _tone(180 + (i % 5) * 15, 24000, seed=i)
            guard.note_output(out, 24000, _rms_norm(out), when=t)
            echo = (_tone(180 + (i % 5) * 15, 16000, amp=3500, seed=i))
            self.assertFalse(
                guard.is_user_speech(echo, 16000, _rms_norm(echo), when=t + 0.03),
                f"self-echo triggered at block {i}")
            t += 0.064
        return guard, t

    def test_self_echo_never_triggers(self):
        self._warmed_guard()

    def test_distinct_voice_over_echo_triggers(self):
        guard, t = self._warmed_guard()
        fired = False
        for i in range(30):
            out = _tone(185, 24000, seed=100 + i)
            guard.note_output(out, 24000, _rms_norm(out), when=t)
            # User voice: different fundamental/formants, comparable level.
            user = _tone(320 + (i % 4) * 25, 16000, amp=7000, seed=200 + i)
            if guard.is_user_speech(user, 16000, _rms_norm(user), when=t + 0.03):
                fired = True
                break
            t += 0.064
        self.assertTrue(fired, "distinct user voice never detected over echo")

    def test_sensitivity_changes_required_blocks(self):
        self.assertLess(EchoGuard(sensitivity=1.0).required_blocks,
                        EchoGuard(sensitivity=0.0).required_blocks)
        g = EchoGuard()
        g.set_sensitivity(2.0)
        self.assertEqual(g.sensitivity, 1.0)


class TestLiveVoiceEngineBargeIn(unittest.TestCase):
    def _engine(self, enabled=True):
        from core.live_voice_engine import LiveVoiceEngine
        e = LiveVoiceEngine()
        e.barge_in.update_settings(BargeInSettings(enabled=enabled))
        e._barge_settings_checked = 1e18  # don't reload from disk in tests
        e.set_state("SPEAKING")
        e.barge_in.begin_response(text="partial answer", source="gemini_live")
        for _ in range(3):
            e.out_audio_queue.put_nowait(b"\x00\x00" * 480)
        return e

    def test_trigger_interruption_drains_records_and_listens(self):
        e = self._engine()
        states = []
        e.on_state_change = states.append
        rec = e.trigger_interruption(source="browser_ws", force=True)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.text, "partial answer")
        self.assertEqual(rec.discarded_chunks, 3)
        self.assertTrue(e.out_audio_queue.empty())
        self.assertEqual(e.state, "LISTENING")
        self.assertIn("LISTENING", states)
        self.assertTrue(e._discard_until_turn_complete)

    def test_voice_interrupt_respects_toggle(self):
        e = self._engine(enabled=False)
        self.assertIsNone(e.trigger_interruption(source="browser_ws"))
        self.assertEqual(e.state, "SPEAKING")
        self.assertIsNotNone(e.trigger_interruption(source="browser_ws", force=True))

    def test_feed_pcm_voice_barge_in_non_pc_source(self):
        e = self._engine()
        loud = _tone(300, 16000, seconds=0.032, amp=12000)
        for _ in range(4):  # VAD onset needs 2 frames
            e.feed_pcm_audio(loud.tobytes(), source="browser_ws")
        self.assertEqual(e.state, "LISTENING")
        self.assertTrue(e.barge_in.history[-1].interrupted)

    def test_feed_pcm_pc_mic_does_not_self_trigger(self):
        # Raw PC mic is gated by EchoGuard in main.py, never here: speaker
        # bleed must not interrupt through this path.
        e = self._engine()
        loud = _tone(300, 16000, seconds=0.032, amp=12000)
        for _ in range(6):
            e.feed_pcm_audio(loud.tobytes(), source="pc_mic")
        self.assertEqual(e.state, "SPEAKING")


if __name__ == "__main__":
    unittest.main()
