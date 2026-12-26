"""Mocked-API tests for core.elevenlabs_tts. No live key, no audio hardware.

Run: python3 -m unittest tests.test_elevenlabs_tts -v
"""

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.elevenlabs_tts import (  # noqa: E402
    ElevenLabsClient, ElevenLabsError, ElevenLabsSpeaker, PERSONA_PRESETS,
    TtsSettings, get_elevenlabs_api_key, persona_prompt_for,
    save_elevenlabs_api_key, speak_with_fallback,
)

FAKE_KEY = "sk-test-not-a-real-key"


class FakeResponse:
    def __init__(self, status=200, body=b"", chunks=None):
        self.status = status
        self._buf = io.BytesIO(body)
        self._chunks = list(chunks) if chunks is not None else None
        self.closed = False

    def read(self, n=-1):
        if self._chunks is not None:
            return self._chunks.pop(0) if self._chunks else b""
        return self._buf.read(n)

    def close(self):
        self.closed = True


class FakeTransport:
    """Records requests; routes by URL substring to canned responses."""

    def __init__(self, routes):
        self.routes = routes  # list of (substring, FakeResponse|Exception)
        self.requests = []

    def __call__(self, method, url, headers, body, timeout):
        self.requests.append({"method": method, "url": url,
                              "headers": dict(headers), "body": body})
        for needle, resp in self.routes:
            if needle in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        return FakeResponse(404, b'{"detail":"not found"}')


def settings(**kw):
    base = dict(provider="elevenlabs", voice_id="voice123",
                voice_name="Test Voice", model_id="eleven_flash_v2_5")
    base.update(kw)
    return TtsSettings(**base)


class SettingsTests(unittest.TestCase):
    def test_defaults_are_gemini_and_safe(self):
        s = TtsSettings.from_app_settings({})
        self.assertEqual(s.provider, "gemini")
        self.assertTrue(s.fallback_enabled)

    def test_round_trip_and_clamping(self):
        s = TtsSettings.from_app_settings({
            "tts_provider": "elevenlabs", "elevenlabs_voice_id": " v1 ",
            "elevenlabs_stability": 7, "elevenlabs_style": -2,
            "elevenlabs_optimize_streaming_latency": 99,
            "tts_persona_preset": "bogus",
        })
        self.assertEqual(s.voice_id, "v1")
        self.assertEqual(s.stability, 1.0)
        self.assertEqual(s.style, 0.0)
        self.assertEqual(s.optimize_streaming_latency, 4)
        self.assertEqual(s.persona_preset, "none")
        again = TtsSettings.from_app_settings(s.to_app_settings())
        self.assertEqual(again.to_app_settings(), s.to_app_settings())

    def test_no_key_in_persisted_settings(self):
        blob = json.dumps(settings().to_app_settings())
        self.assertNotIn("api_key", blob)
        self.assertNotIn(FAKE_KEY, blob)


class PersonaTests(unittest.TestCase):
    def test_assertive_loyal_preset(self):
        s = settings()
        preset = s.apply_preset("assertive_loyal")
        self.assertEqual(preset.label, "Assertive & Loyal (female)")
        self.assertIn("assertive woman", s.persona_prompt)
        self.assertIn("loyal", s.persona_prompt)
        self.assertEqual((s.stability, s.similarity_boost, s.style),
                         (0.35, 0.80, 0.45))
        self.assertIn("female voice", preset.voice_hint)

    def test_editable_prompt_wins_over_preset_seed(self):
        s = settings(persona_preset="assertive_loyal",
                     persona_prompt="  My own words. ")
        self.assertEqual(persona_prompt_for(s), "My own words.")
        s.persona_prompt = ""
        self.assertEqual(persona_prompt_for(s),
                         PERSONA_PRESETS["assertive_loyal"].prompt)


class ApiKeyTests(unittest.TestCase):
    def test_env_wins_then_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "api_keys.json"
            save_elevenlabs_api_key("file-key", path)
            self.assertEqual(get_elevenlabs_api_key(path, {}), "file-key")
            self.assertEqual(
                get_elevenlabs_api_key(path, {"ELEVENLABS_API_KEY": "env-key"}),
                "env-key")
            # Existing provider keys survive the save.
            data = json.loads(path.read_text())
            data["gemini_api_key"] = "keep-me"
            path.write_text(json.dumps(data))
            save_elevenlabs_api_key("file-key-2", path)
            data = json.loads(path.read_text())
            self.assertEqual(data["gemini_api_key"], "keep-me")
            self.assertEqual(data["elevenlabs_api_key"], "file-key-2")


class ClientTests(unittest.TestCase):
    def test_list_voices_sends_key_header_and_parses(self):
        body = json.dumps({"voices": [
            {"voice_id": "a1", "name": "Aria", "category": "premade",
             "labels": {"gender": "female"}},
            {"name": "no id - skipped"},
        ]}).encode()
        t = FakeTransport([("/v1/voices", FakeResponse(200, body))])
        voices = ElevenLabsClient(FAKE_KEY, transport=t).list_voices()
        self.assertEqual(voices, [{"voice_id": "a1", "name": "Aria",
                                   "category": "premade",
                                   "labels": {"gender": "female"}}])
        self.assertEqual(t.requests[0]["headers"]["xi-api-key"], FAKE_KEY)

    def test_list_models_filters_non_tts(self):
        body = json.dumps([
            {"model_id": "eleven_flash_v2_5", "name": "Flash",
             "can_do_text_to_speech": True},
            {"model_id": "sts_only", "name": "STS",
             "can_do_text_to_speech": False},
        ]).encode()
        t = FakeTransport([("/v1/models", FakeResponse(200, body))])
        models = ElevenLabsClient(FAKE_KEY, transport=t).list_models()
        self.assertEqual([m["model_id"] for m in models], ["eleven_flash_v2_5"])

    def test_stream_request_shape_and_chunks(self):
        t = FakeTransport([("/stream", FakeResponse(200, chunks=[b"\x01\x02", b"\x03\x04"]))])
        client = ElevenLabsClient(FAKE_KEY, transport=t)
        chunks = list(client.stream_tts("Hello.", settings(stability=0.35)))
        self.assertEqual(chunks, [b"\x01\x02", b"\x03\x04"])
        req = t.requests[0]
        self.assertIn("/v1/text-to-speech/voice123/stream", req["url"])
        self.assertIn("output_format=pcm_24000", req["url"])
        self.assertIn("optimize_streaming_latency=3", req["url"])
        payload = json.loads(req["body"])
        self.assertEqual(payload["text"], "Hello.")
        self.assertEqual(payload["model_id"], "eleven_flash_v2_5")
        self.assertEqual(payload["voice_settings"]["stability"], 0.35)
        self.assertNotIn(FAKE_KEY, req["url"])
        self.assertNotIn(FAKE_KEY, req["body"].decode())

    def test_http_errors_are_friendly_and_keyless(self):
        for status, needle in [(401, "rejected the API key"),
                               (429, "rate limit"), (404, "Refresh")]:
            t = FakeTransport([("/v1/voices", FakeResponse(
                status, b'{"detail":{"message":"nope"}}'))])
            with self.assertRaises(ElevenLabsError) as ctx:
                ElevenLabsClient(FAKE_KEY, transport=t).list_voices()
            self.assertIn(needle, str(ctx.exception))
            self.assertNotIn(FAKE_KEY, str(ctx.exception))
            self.assertEqual(ctx.exception.status, status)

    def test_missing_key_and_voice_fail_before_network(self):
        t = FakeTransport([])
        with self.assertRaises(ElevenLabsError):
            ElevenLabsClient("", transport=t).list_voices()
        with self.assertRaises(ElevenLabsError) as ctx:
            list(ElevenLabsClient(FAKE_KEY, transport=t).stream_tts(
                "hi", settings(voice_id="")))
        self.assertIn("No ElevenLabs voice selected", str(ctx.exception))
        self.assertEqual(t.requests, [])

    def test_network_failure_wrapped(self):
        t = FakeTransport([("/v1/voices", OSError("dns boom"))])
        with self.assertRaises(ElevenLabsError) as ctx:
            ElevenLabsClient(FAKE_KEY, transport=t).list_voices()
        self.assertIn("Could not reach ElevenLabs", str(ctx.exception))


class SpeakerTests(unittest.TestCase):
    def make_speaker(self, transport, sink_chunks):
        def sink_factory():
            def sink(chunk):
                sink_chunks.append(chunk)
            sink.close = lambda: None
            return sink
        return ElevenLabsSpeaker(
            client_factory=lambda: ElevenLabsClient(FAKE_KEY, transport=transport),
            sink_factory=sink_factory)

    def test_streamed_playback(self):
        got = []
        t = FakeTransport([("/stream", FakeResponse(200, chunks=[b"aa", b"bb", b"cc"]))])
        result = self.make_speaker(t, got).speak("Hello.", settings())
        self.assertTrue(result["ok"])
        self.assertEqual(result["bytes_played"], 6)
        self.assertEqual(got, [b"aa", b"bb", b"cc"])

    def test_barge_in_stop_halts_between_chunks(self):
        got = []
        speaker = None

        def sink_factory():
            def sink(chunk):
                got.append(chunk)
                speaker.stop()  # simulate barge-in after first chunk
            sink.close = lambda: None
            return sink

        t = FakeTransport([("/stream", FakeResponse(
            200, chunks=[b"aa", b"bb", b"cc", b"dd"]))])
        speaker = ElevenLabsSpeaker(
            client_factory=lambda: ElevenLabsClient(FAKE_KEY, transport=t),
            sink_factory=sink_factory)
        result = speaker.speak("Long reply.", settings())
        self.assertTrue(result["ok"])
        self.assertTrue(result["interrupted"])
        self.assertEqual(got, [b"aa"])

    def test_on_output_receives_each_played_chunk(self):
        # Integration hookup: main feeds these chunks to
        # EchoGuard.note_output so barge-in covers ElevenLabs speech.
        # A raising callback must not disturb playback.
        heard, got = [], []
        t = FakeTransport([("/stream", FakeResponse(
            200, chunks=[b"aa", b"bb"]))])

        def on_output(chunk):
            heard.append(chunk)
            raise RuntimeError("echo bookkeeping blew up")

        result = speak_with_fallback(
            "Hello.", settings(), speaker=self.make_speaker(t, got),
            on_output=on_output)
        self.assertTrue(result["ok"])
        self.assertEqual(heard, [b"aa", b"bb"])
        self.assertEqual(got, [b"aa", b"bb"])

    def test_empty_audio_is_failure_not_success(self):
        t = FakeTransport([("/stream", FakeResponse(200, chunks=[]))])
        result = self.make_speaker(t, []).speak("Hello.", settings())
        self.assertFalse(result["ok"])
        self.assertIn("no audio", result["error"])


class FallbackTests(unittest.TestCase):
    def speaker_with(self, transport):
        return ElevenLabsSpeaker(
            client_factory=lambda: ElevenLabsClient(FAKE_KEY, transport=transport),
            sink_factory=lambda: (lambda chunk: None))

    def test_failure_announces_then_falls_back(self):
        t = FakeTransport([("/stream", FakeResponse(401, b'{"detail":"bad key"}'))])
        notices, fell_back = [], []
        result = speak_with_fallback(
            "Hello.", settings(), fallback_fn=fell_back.append,
            notice_fn=notices.append, speaker=self.speaker_with(t))
        self.assertTrue(result["ok"])
        self.assertTrue(result["fallback_used"])
        self.assertEqual(fell_back, ["Hello."])
        self.assertEqual(len(notices), 1)
        self.assertIn("Falling back to the system voice", notices[0])
        self.assertNotIn(FAKE_KEY, notices[0])

    def test_fallback_disabled_is_honest_failure(self):
        t = FakeTransport([("/stream", FakeResponse(429, b"{}"))])
        notices = []
        result = speak_with_fallback(
            "Hello.", settings(fallback_enabled=False),
            fallback_fn=lambda text: self.fail("must not fall back"),
            notice_fn=notices.append, speaker=self.speaker_with(t))
        self.assertFalse(result["ok"])
        self.assertIn("nothing was spoken", notices[0])

    def test_success_needs_no_notice_or_fallback(self):
        t = FakeTransport([("/stream", FakeResponse(200, chunks=[b"aa"]))])
        result = speak_with_fallback(
            "Hello.", settings(),
            fallback_fn=lambda text: self.fail("must not fall back"),
            notice_fn=lambda msg: self.fail("must not notice"),
            speaker=self.speaker_with(t))
        self.assertEqual(result["provider"], "elevenlabs")
        self.assertFalse(result["fallback_used"])

    def test_partial_playback_not_replayed(self):
        calls = {"n": 0}

        def sink_factory():
            def sink(chunk):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("speaker unplugged")
            sink.close = lambda: None
            return sink

        t = FakeTransport([("/stream", FakeResponse(200, chunks=[b"aa", b"bb"]))])
        speaker = ElevenLabsSpeaker(
            client_factory=lambda: ElevenLabsClient(FAKE_KEY, transport=t),
            sink_factory=sink_factory)
        notices = []
        result = speak_with_fallback(
            "Hello.", settings(),
            fallback_fn=lambda text: self.fail("must not replay"),
            notice_fn=notices.append, speaker=speaker)
        self.assertFalse(result["ok"])
        self.assertIn("not replayed", notices[0])


if __name__ == "__main__":
    unittest.main()
