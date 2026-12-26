"""core/elevenlabs_tts.py - ElevenLabs TTS provider for Helios-Ai.

Sits alongside the existing voices:
  * "gemini"     - Gemini Live native audio (Charon), the current default
  * "system"     - Edge TTS / Windows SAPI via actions.attention_monitor
  * "elevenlabs" - this module: streamed ElevenLabs speech

Honesty rules baked in:
  * The API key comes from the ELEVENLABS_API_KEY environment variable or
    the existing api_keys.json pattern ("elevenlabs_api_key"). It is never
    written to code, settings, logs, or error messages.
  * Any ElevenLabs failure produces an explicit notice (via the caller's
    notice callback) BEFORE falling back, and the result dict says plainly
    whether fallback was used. Nothing here reports fake success.
  * Playback is streamed PCM (24 kHz mono s16le, matching the Gemini Live
    receive rate) written to the speaker as chunks arrive, and stop() -
    called from the barge-in path - halts it between chunks.

No new dependency: HTTP uses urllib, playback uses sounddevice (already
required). Transport and player are injectable so tests run fully mocked,
with no live key and no audio hardware.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

API_BASE = "https://api.elevenlabs.io"
SAMPLE_RATE = 24000  # pcm_24000, same rate the Gemini Live pipeline plays
OUTPUT_FORMAT = "pcm_24000"

PROVIDERS = ("gemini", "elevenlabs", "system")

# Static model list used to populate the picker before/without an API call.
# "Refresh voices" also refreshes models from GET /v1/models when a key is set.
KNOWN_MODELS = (
    ("eleven_flash_v2_5", "Flash v2.5 (lowest latency)"),
    ("eleven_turbo_v2_5", "Turbo v2.5 (low latency)"),
    ("eleven_multilingual_v2", "Multilingual v2 (best quality)"),
    ("eleven_v3", "v3 (expressive, higher latency)"),
)
DEFAULT_MODEL_ID = "eleven_flash_v2_5"


class ElevenLabsError(Exception):
    """User-facing ElevenLabs failure. Never contains the API key."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------
# Persona presets
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class PersonaPreset:
    key: str
    label: str
    prompt: str
    stability: float
    similarity_boost: float
    style: float
    voice_hint: str


PERSONA_PRESETS: dict[str, PersonaPreset] = {
    "none": PersonaPreset(
        key="none",
        label="None (default Helios persona)",
        prompt="",
        stability=0.5,
        similarity_boost=0.75,
        style=0.0,
        voice_hint="",
    ),
    # Jace's requested register, kept tasteful: forceful and commanding in
    # delivery, completely loyal and deferential to him. The prompt text is
    # editable in Settings; applying the preset only seeds it plus the
    # suggested voice settings below. Pick a female voice from the voice
    # list to match - the preset cannot change a voice's identity itself.
    "assertive_loyal": PersonaPreset(
        key="assertive_loyal",
        label="Assertive & Loyal (female)",
        prompt=(
            "Voice persona: speak as a confident, assertive woman - direct, "
            "commanding, and unafraid to push back on a bad idea, with a "
            "sharp edge when something is wrong or sloppy. Underneath that "
            "edge you are completely loyal and devoted to Jace: his word is "
            "final, you serve his interests first, and once he decides, you "
            "comply fully and without sulking. Address him respectfully, "
            "keep replies tight and punchy, and let warmth show only for "
            "him. Never be coy, flirtatious with anyone else, or explicit."
        ),
        stability=0.35,       # lower = more expressive, less monotone
        similarity_boost=0.80,
        style=0.45,           # more character; very high values can distort
        voice_hint=(
            "Pick a female voice from your ElevenLabs voice list (Refresh "
            "voices, then choose one whose preview sounds assertive). The "
            "preset sets tone and sliders; it cannot turn a male voice female."
        ),
    ),
    "calm_professional": PersonaPreset(
        key="calm_professional",
        label="Calm & Professional",
        prompt=(
            "Voice persona: calm, measured, and professional. Even pace, "
            "no theatrics, precise wording."
        ),
        stability=0.65,
        similarity_boost=0.75,
        style=0.10,
        voice_hint="",
    ),
}


def persona_prompt_for(settings: "TtsSettings") -> str:
    """Editable prompt text wins; falls back to the preset's seed text."""
    if settings.persona_prompt.strip():
        return settings.persona_prompt.strip()
    preset = PERSONA_PRESETS.get(settings.persona_preset)
    return preset.prompt if preset else ""


# --------------------------------------------------------------------------
# Settings (persisted in config/app_settings.json via config_manager)
# --------------------------------------------------------------------------

def _clamp01(value, default: float) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return default


@dataclass
class TtsSettings:
    provider: str = "gemini"                 # gemini | elevenlabs | system
    voice_id: str = ""
    voice_name: str = ""
    model_id: str = DEFAULT_MODEL_ID
    stability: float = 0.5
    similarity_boost: float = 0.75
    style: float = 0.0
    use_speaker_boost: bool = True
    optimize_streaming_latency: int = 3      # 0-4; higher = faster first audio
    persona_preset: str = "none"
    persona_prompt: str = ""                 # editable override of preset text
    fallback_enabled: bool = True

    @classmethod
    def from_app_settings(cls, data: Optional[dict]) -> "TtsSettings":
        d = data or {}
        provider = str(d.get("tts_provider", "gemini") or "gemini").lower()
        if provider not in PROVIDERS:
            provider = "gemini"
        try:
            latency = int(d.get("elevenlabs_optimize_streaming_latency", 3))
        except (TypeError, ValueError):
            latency = 3
        preset = str(d.get("tts_persona_preset", "none") or "none")
        if preset not in PERSONA_PRESETS:
            preset = "none"
        return cls(
            provider=provider,
            voice_id=str(d.get("elevenlabs_voice_id", "") or "").strip(),
            voice_name=str(d.get("elevenlabs_voice_name", "") or "").strip(),
            model_id=str(d.get("elevenlabs_model_id", "") or "").strip() or DEFAULT_MODEL_ID,
            stability=_clamp01(d.get("elevenlabs_stability"), 0.5),
            similarity_boost=_clamp01(d.get("elevenlabs_similarity_boost"), 0.75),
            style=_clamp01(d.get("elevenlabs_style"), 0.0),
            use_speaker_boost=bool(d.get("elevenlabs_use_speaker_boost", True)),
            optimize_streaming_latency=max(0, min(4, latency)),
            persona_preset=preset,
            persona_prompt=str(d.get("tts_persona_prompt", "") or ""),
            fallback_enabled=bool(d.get("tts_fallback_enabled", True)),
        )

    def to_app_settings(self) -> dict:
        """Keys written to app_settings.json. Deliberately no API key here."""
        return {
            "tts_provider": self.provider,
            "elevenlabs_voice_id": self.voice_id,
            "elevenlabs_voice_name": self.voice_name,
            "elevenlabs_model_id": self.model_id,
            "elevenlabs_stability": self.stability,
            "elevenlabs_similarity_boost": self.similarity_boost,
            "elevenlabs_style": self.style,
            "elevenlabs_use_speaker_boost": self.use_speaker_boost,
            "elevenlabs_optimize_streaming_latency": self.optimize_streaming_latency,
            "tts_persona_preset": self.persona_preset,
            "tts_persona_prompt": self.persona_prompt,
            "tts_fallback_enabled": self.fallback_enabled,
        }

    def apply_preset(self, preset_key: str) -> PersonaPreset:
        preset = PERSONA_PRESETS.get(preset_key, PERSONA_PRESETS["none"])
        self.persona_preset = preset.key
        self.persona_prompt = preset.prompt
        self.stability = preset.stability
        self.similarity_boost = preset.similarity_boost
        self.style = preset.style
        return preset

    def voice_settings_payload(self) -> dict:
        return {
            "stability": self.stability,
            "similarity_boost": self.similarity_boost,
            "style": self.style,
            "use_speaker_boost": self.use_speaker_boost,
        }


def load_tts_settings() -> TtsSettings:
    try:
        from memory import config_manager
        return TtsSettings.from_app_settings(config_manager.load_settings())
    except Exception:
        return TtsSettings()


# --------------------------------------------------------------------------
# API key: env first, then the existing api_keys.json pattern. Never logged.
# --------------------------------------------------------------------------

def _api_keys_path() -> Path:
    from core.user_paths import get_user_data_dir
    return get_user_data_dir() / "config" / "api_keys.json"


def get_elevenlabs_api_key(api_keys_path: Optional[Path] = None,
                           environ: Optional[dict] = None) -> str:
    env = os.environ if environ is None else environ
    key = str(env.get("ELEVENLABS_API_KEY", "") or "").strip()
    if key:
        return key
    try:
        path = api_keys_path or _api_keys_path()
        with open(path, "r", encoding="utf-8") as f:
            return str(json.load(f).get("elevenlabs_api_key", "") or "").strip()
    except Exception:
        return ""


def save_elevenlabs_api_key(key: str, api_keys_path: Optional[Path] = None) -> None:
    """Persist into api_keys.json alongside the other provider keys."""
    path = api_keys_path or _api_keys_path()
    data = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}
    data["elevenlabs_api_key"] = (key or "").strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)


def key_is_configured(api_keys_path: Optional[Path] = None,
                      environ: Optional[dict] = None) -> bool:
    return bool(get_elevenlabs_api_key(api_keys_path, environ))


# --------------------------------------------------------------------------
# HTTP client (injectable transport for tests)
# --------------------------------------------------------------------------

# transport(method, url, headers, body_bytes|None, timeout) -> response object
# with .status, .read(n) -> bytes, .close(). urllib's response fits.
Transport = Callable[[str, str, dict, Optional[bytes], float], object]


def _urllib_transport(method, url, headers, body, timeout):
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        return exc  # has .status/.read like a response; handled by caller


def _friendly_http_error(status: int, detail: str = "") -> ElevenLabsError:
    hints = {
        401: "ElevenLabs rejected the API key (401). Check the key in Settings.",
        402: "ElevenLabs says payment/credits are required (402).",
        404: "ElevenLabs could not find that voice or model (404). Refresh the voice list.",
        422: "ElevenLabs rejected the request settings (422).",
        429: "ElevenLabs rate limit or quota reached (429).",
    }
    msg = hints.get(status, f"ElevenLabs request failed (HTTP {status}).")
    if detail:
        msg = f"{msg} {detail}"
    return ElevenLabsError(msg, status=status)


class ElevenLabsClient:
    def __init__(self, api_key: str, transport: Optional[Transport] = None,
                 timeout: float = 30.0):
        self._api_key = (api_key or "").strip()
        self._transport = transport or _urllib_transport
        self._timeout = timeout

    def _headers(self, accept: str) -> dict:
        return {
            "xi-api-key": self._api_key,
            "Accept": accept,
            "Content-Type": "application/json",
        }

    def _require_key(self) -> None:
        if not self._api_key:
            raise ElevenLabsError(
                "No ElevenLabs API key configured. Add one in Settings "
                "(Voice) or set ELEVENLABS_API_KEY.")

    def _get_json(self, path: str) -> dict:
        self._require_key()
        try:
            resp = self._transport("GET", API_BASE + path,
                                   self._headers("application/json"),
                                   None, self._timeout)
        except ElevenLabsError:
            raise
        except Exception as exc:
            raise ElevenLabsError(f"Could not reach ElevenLabs: {exc}") from exc
        try:
            status = int(getattr(resp, "status", 200) or 200)
            raw = resp.read() or b""
        finally:
            try:
                resp.close()
            except Exception:
                pass
        if status >= 400:
            raise _friendly_http_error(status, _error_detail(raw))
        try:
            return json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception as exc:
            raise ElevenLabsError("ElevenLabs returned unreadable data.") from exc

    def list_voices(self) -> list[dict]:
        """[{'voice_id','name','category','labels'}...] from GET /v1/voices."""
        data = self._get_json("/v1/voices")
        voices = []
        for v in data.get("voices", []) or []:
            if not isinstance(v, dict) or not v.get("voice_id"):
                continue
            voices.append({
                "voice_id": str(v["voice_id"]),
                "name": str(v.get("name") or v["voice_id"]),
                "category": str(v.get("category") or ""),
                "labels": v.get("labels") if isinstance(v.get("labels"), dict) else {},
            })
        return voices

    def list_models(self) -> list[dict]:
        """[{'model_id','name'}...] from GET /v1/models (TTS-capable only)."""
        data = self._get_json("/v1/models")
        models = []
        items = data if isinstance(data, list) else data.get("models", [])
        for m in items or []:
            if not isinstance(m, dict) or not m.get("model_id"):
                continue
            if m.get("can_do_text_to_speech") is False:
                continue
            models.append({"model_id": str(m["model_id"]),
                           "name": str(m.get("name") or m["model_id"])})
        return models

    def stream_tts(self, text: str, settings: TtsSettings,
                   stop_event: Optional[threading.Event] = None,
                   chunk_size: int = 4096) -> Iterable[bytes]:
        """Yield streamed PCM chunks; stops early if stop_event is set.

        Raises ElevenLabsError before yielding anything on HTTP failure, so
        the caller can fall back cleanly instead of playing half a sentence
        in one voice and half in another. (A mid-stream network drop after
        some audio has played is reported by the caller as interrupted
        playback; it does not replay the text in the fallback voice.)
        """
        self._require_key()
        if not settings.voice_id:
            raise ElevenLabsError(
                "No ElevenLabs voice selected. Refresh voices in Settings "
                "and pick one.")
        query = urllib.parse.urlencode({
            "output_format": OUTPUT_FORMAT,
            "optimize_streaming_latency": settings.optimize_streaming_latency,
        })
        url = (f"{API_BASE}/v1/text-to-speech/"
               f"{urllib.parse.quote(settings.voice_id, safe='')}/stream?{query}")
        body = json.dumps({
            "text": text,
            "model_id": settings.model_id,
            "voice_settings": settings.voice_settings_payload(),
        }).encode("utf-8")
        try:
            resp = self._transport("POST", url, self._headers("audio/pcm"),
                                   body, self._timeout)
        except ElevenLabsError:
            raise
        except Exception as exc:
            raise ElevenLabsError(f"Could not reach ElevenLabs: {exc}") from exc
        status = int(getattr(resp, "status", 200) or 200)
        if status >= 400:
            try:
                raw = resp.read() or b""
            except Exception:
                raw = b""
            try:
                resp.close()
            except Exception:
                pass
            raise _friendly_http_error(status, _error_detail(raw))
        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                resp.close()
            except Exception:
                pass


def _error_detail(raw: bytes) -> str:
    """Short server detail for the notice; never echoes request headers/key."""
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
        detail = data.get("detail") if isinstance(data, dict) else None
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("status") or ""
        text = str(detail or "").strip()
        return text[:160]
    except Exception:
        return ""


# --------------------------------------------------------------------------
# Playback + provider routing with explicit-notice fallback
# --------------------------------------------------------------------------

# player sink: callable(pcm_bytes) writes one chunk; may raise on device error
PlayerSink = Callable[[bytes], None]


def _sounddevice_sink_factory():
    """Default sink: sounddevice raw PCM stream at 24 kHz (existing dep)."""
    import sounddevice as sd
    stream = sd.RawOutputStream(samplerate=SAMPLE_RATE, channels=1,
                                dtype="int16")
    stream.start()

    def sink(chunk: bytes) -> None:
        stream.write(chunk)

    sink.close = lambda: (stream.stop(), stream.close())  # type: ignore[attr-defined]
    return sink


class ElevenLabsSpeaker:
    """Thread-safe streamed playback with a barge-in stop hook."""

    def __init__(self, client_factory: Optional[Callable[[], ElevenLabsClient]] = None,
                 sink_factory: Optional[Callable[[], PlayerSink]] = None):
        self._client_factory = client_factory or (
            lambda: ElevenLabsClient(get_elevenlabs_api_key()))
        self._sink_factory = sink_factory or _sounddevice_sink_factory
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._playing = False
        self._active_sink: Optional[PlayerSink] = None

    @property
    def is_playing(self) -> bool:
        with self._lock:
            return self._playing

    def stop(self) -> None:
        """Barge-in hook: halt playback between chunks and close the sink."""
        self._stop_event.set()
        with self._lock:
            sink = self._active_sink
        close = getattr(sink, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    def speak(self, text: str, settings: TtsSettings,
              on_output: Optional[Callable[[bytes], None]] = None) -> dict:
        """Stream + play. Returns {ok, interrupted, bytes_played, error}.

        Raises nothing: failures come back in the result so the router can
        announce + fall back. `interrupted` means stop() (barge-in) cut it
        short - that is a success of the interrupt, not a failure to retry.
        `on_output(chunk)` (optional) is called with each PCM chunk as it
        is played, so the caller can feed EchoGuard.note_output and
        barge-in can tell our own voice from the user's; its errors are
        swallowed so bookkeeping never disturbs playback.
        """
        text = (text or "").strip()
        if not text:
            return {"ok": True, "interrupted": False, "bytes_played": 0, "error": ""}
        self._stop_event.clear()
        played = 0
        sink = None
        with self._lock:
            self._playing = True
        try:
            client = self._client_factory()
            chunks = client.stream_tts(text, settings, stop_event=self._stop_event)
            for chunk in chunks:
                if self._stop_event.is_set():
                    break
                if sink is None:
                    sink = self._sink_factory()
                    with self._lock:
                        self._active_sink = sink
                sink(chunk)
                played += len(chunk)
                if on_output is not None:
                    try:
                        on_output(chunk)
                    except Exception:
                        pass
            interrupted = self._stop_event.is_set()
            if played == 0 and not interrupted:
                return {"ok": False, "interrupted": False, "bytes_played": 0,
                        "error": "ElevenLabs returned no audio."}
            return {"ok": True, "interrupted": interrupted,
                    "bytes_played": played, "error": ""}
        except ElevenLabsError as exc:
            return {"ok": False, "interrupted": False,
                    "bytes_played": played, "error": str(exc)}
        except Exception as exc:  # audio device, unexpected transport, ...
            if self._stop_event.is_set():
                return {"ok": True, "interrupted": True,
                        "bytes_played": played, "error": ""}
            return {"ok": False, "interrupted": False, "bytes_played": played,
                    "error": f"ElevenLabs playback failed: {exc}"}
        finally:
            with self._lock:
                self._playing = False
                self._active_sink = None
            close = getattr(sink, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass


_speaker: Optional[ElevenLabsSpeaker] = None
_speaker_lock = threading.Lock()


def get_speaker() -> ElevenLabsSpeaker:
    global _speaker
    with _speaker_lock:
        if _speaker is None:
            _speaker = ElevenLabsSpeaker()
        return _speaker


def stop_elevenlabs_speech() -> None:
    """Module-level stop for main.trigger_barge_in (safe if never started)."""
    with _speaker_lock:
        speaker = _speaker
    if speaker is not None:
        speaker.stop()


def speak_with_fallback(text: str, settings: TtsSettings,
                        fallback_fn: Optional[Callable[[str], None]] = None,
                        notice_fn: Optional[Callable[[str], None]] = None,
                        speaker: Optional[ElevenLabsSpeaker] = None,
                        fallback_name: str = "system voice",
                        on_output: Optional[Callable[[bytes], None]] = None) -> dict:
    """Speak via ElevenLabs; on failure, announce explicitly, then fall back.

    Returns {ok, provider, fallback_used, interrupted, error, notice}.
    If fallback is disabled or unavailable, ok=False and the notice says so -
    the caller must not present that as delivered speech.
    """
    speaker = speaker or get_speaker()
    result = speaker.speak(text, settings, on_output=on_output)
    if result["ok"]:
        return {"ok": True, "provider": "elevenlabs", "fallback_used": False,
                "interrupted": result["interrupted"], "error": "", "notice": ""}

    error = result["error"] or "ElevenLabs voice failed."
    # Partial audio already played: replaying the whole text in another
    # voice would double-speak. Announce and stop instead.
    if result["bytes_played"] > 0:
        notice = (f"{error} Playback stopped part-way; the rest was not "
                  f"replayed in the {fallback_name}.")
        if notice_fn:
            notice_fn(notice)
        return {"ok": False, "provider": "elevenlabs", "fallback_used": False,
                "interrupted": False, "error": error, "notice": notice}

    if settings.fallback_enabled and fallback_fn is not None:
        notice = f"{error} Falling back to the {fallback_name} for this reply."
        if notice_fn:
            notice_fn(notice)
        try:
            fallback_fn(text)
        except Exception as exc:
            notice2 = f"Fallback {fallback_name} also failed: {exc}"
            if notice_fn:
                notice_fn(notice2)
            return {"ok": False, "provider": "elevenlabs",
                    "fallback_used": True, "interrupted": False,
                    "error": error, "notice": f"{notice} {notice2}"}
        return {"ok": True, "provider": "fallback", "fallback_used": True,
                "interrupted": False, "error": error, "notice": notice}

    notice = (f"{error} Fallback is "
              f"{'disabled in Settings' if not settings.fallback_enabled else 'unavailable'}, "
              "so nothing was spoken.")
    if notice_fn:
        notice_fn(notice)
    return {"ok": False, "provider": "elevenlabs", "fallback_used": False,
            "interrupted": False, "error": error, "notice": notice}
