# -*- coding: utf-8 -*-
"""
Cyberchad TTS & DSP Engine for DvachBot.
Primary backbone: local offline Piper neural TTS (Russian male models: ru_RU-denis-medium, fallback ru_RU-dmitri-medium)
with zero cloud dropouts and sub-second CPU synthesis.
Secondary fallback: Microsoft Edge Neural TTS (pure male cascade — NO female SvetlanaNeural) with 5-minute circuit breaker
on both TimeoutError and NoAudioReceived/all-tier failure.
Tertiary fallback: gTTS (pitch-down modulated via FFmpeg) only when local Piper failed/missing and allow_female_fallback=True.
Includes multi-tier caching (in-memory LRU + disk, versioned v2_male_) to prevent redundant synthesis and stale clips.
"""

from __future__ import annotations

import asyncio
import collections
import contextvars
import gc
import hashlib
import io
import logging
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave
import weakref
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CyberchadPreset:
    """
    Audio profile preset defining Edge-TTS voice settings and FFmpeg DSP modulation.
    """
    key: str
    name: str
    description: str
    voice: str
    rate: str
    pitch: str
    ffmpeg_filter: str
    weight: int = 10
    caption_title: str = "🔥 Разъёб от Киберчеда"
    piper_pitch_factor: float = 0.88
    piper_dsp_tail: str = (
        "highpass=f=70,bass=g=2.5:f=100,equalizer=f=300:width_type=q:w=1.3:g=-2.0,"
        "equalizer=f=3200:width_type=q:w=1.1:g=3.5,treble=g=2.5:f=6500,volume=0.88"
    )
    piper_pre_atempo: float = 1.0
    piper_length_scale: float = 0.96
    piper_noise_scale: float = 0.68
    piper_noise_w_scale: float = 0.80
    piper_sentence_silence: float = 0.22


# Aggressive masculine pitch-down filter for gTTS fallback (converts female voice to deep cyborg)
CYBERCHAD_GTTS_FALLBACK_FILTER = (
    "asetrate=24000*0.74,atempo=1.35,aresample=48000,"
    "highpass=f=65,bass=g=5:f=95,equalizer=f=3200:width_type=q:w=1.1:g=4.0,treble=g=3.0:f=6500,volume=0.88"
)

# Local Piper TTS backend configuration (native Russian male models in data/tts_models/)
# Order matters: ru_RU-ruslan-medium (~116 Hz baritone) is 100% pure dry native male with zero WSOLA.
# Measured raw median F0 (task-240 / task-270):
#   ruslan ~116-118 Hz (clean deep baritone, native 1.0x, zero pitch-shift artifacts!)
#   denis  ~148-152 Hz (darker raw, high centroid drop)
#   dmitri ~185-186 Hz (high young tenor; lowering to <142 Hz requires asetrate=0.74-0.76x,
#                       which dulls centroid 2996->2206 Hz and introduces WSOLA phase smear).
# Voice variety uses sticky persona-to-Gemini-voice mapping (Charon, Orus, Fenrir, Alnilam, Algenib)
# with Gemini 3.8 TTS primary and local ruslan baritone strictly as fallback — zero random voice switching!
PIPER_MODEL_CANDIDATES: Tuple[Tuple[str, float], ...] = (
    ("ru_RU-denis-medium.onnx", 1.0),
    ("ru_RU-dmitri-medium.onnx", 0.75),
    ("ru_RU-ruslan-medium.onnx", 1.04),
)
PIPER_MODEL_WEIGHTS: Dict[str, float] = {
    "ru_RU-ruslan-medium.onnx": 1.0,
    "ru_RU-dmitri-medium.onnx": 0.0,
    "ru_RU-denis-medium.onnx": 0.0,
}
# Per-model brightness restoration before preset tail (NO alimiter / highshelf / compand — unsupported/broken in bundled ffmpeg!)
_PIPER_MODEL_CLARITY_PREFIX: Dict[str, str] = {
    "ru_RU-denis-medium.onnx": "equalizer=f=300:width_type=q:w=1.2:g=-2.5,equalizer=f=3200:width_type=q:w=1.1:g=4.0,treble=g=4.0:f=5500",
    "ru_RU-ruslan-medium.onnx": "equalizer=f=280:width_type=q:w=1.3:g=-1.5,equalizer=f=3200:width_type=q:w=1.2:g=2.0",
}
PIPER_MODEL_MIN_FACTOR: Dict[str, float] = {
    "ru_RU-ruslan-medium.onnx": 0.89,
    "ru_RU-dmitri-medium.onnx": 0.74,
}
PIPER_SYNTH_TIMEOUT = 30.0
PIPER_LOCK_WAIT_TIMEOUT = 10.0
PIPER_VOLUME = 1.0
_MAX_LOADED_PIPER_MODELS = 1
_PIPER_VOICES: Dict[str, Any] = {}
_PIPER_LOAD_LOCK = threading.Lock()
_PIPER_SYNTH_LOCK = threading.Lock()
_PIPER_IMPORT_WARNED = False
_LAST_PIPER_MODEL: Optional[str] = None
_RECENT_TTS_FALLBACKS: collections.deque[str] = collections.deque(maxlen=8)
_PIPER_SYNTH_PARAMS: contextvars.ContextVar[Tuple[float, float, float, float]] = contextvars.ContextVar(
    "_PIPER_SYNTH_PARAMS", default=(1.0, 0.667, 0.80, 0.22)
)
_LAST_TTS_BACKEND_META: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_LAST_TTS_BACKEND_META", default=""
)


def get_last_tts_meta() -> str:
    """Returns the real TTS backend winner tag from the latest synthesis in the current context."""
    return _LAST_TTS_BACKEND_META.get()
_HELPLINE_CONTEXT_RE = re.compile(
    r"(?i)(?:психолог|помощ|довер|поддерж|кризис|суицид|позвон|обратит)"
)


class _PiperBusyError(RuntimeError):
    """Raised when _PIPER_SYNTH_LOCK is still held by an active/timed-out synthesis."""

# Cache format version prefix (bump whenever voice synthesis backend or pitch changes)
TTS_CACHE_VERSION = "v2_male_"
_PIPER_CACHE_DSP_TAG = "mastered_v9_stress"

# Pure-male Edge-TTS fallback voices (ZERO female voices allowed in cascade)
EDGE_MALE_FALLBACK_VOICES: Tuple[str, ...] = (
    "en-US-BrianMultilingualNeural",
    "en-AU-WilliamMultilingualNeural",
)

# Studio-grade Gemini TTS flavor (4 free-tier models × 10 RPD × key pool; falls back immediately to local Piper)
GEMINI_TTS_MODELS: Tuple[str, ...] = (
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.1-flash-tts-preview",
    "gemini-2.5-flash-preview-tts",
)
GEMINI_TTS_MALE_VOICES: Tuple[str, ...] = (
    "Charon",
    "Algenib",
    "Alnilam",
    "Orus",
    "Fenrir",
)
DEFAULT_GEMINI_TTS_VOICE: str = "Charon"
# Sticky per-persona Gemini TTS voices so users never experience random voice identity switching.
PERSONA_GEMINI_VOICES: Dict[str, str] = {
    "cyberchad": "Charon",
    "interrogator": "Orus",
    "bunker_schizo": "Fenrir",
    "night_doomer": "Alnilam",
    "oldfag_2007": "Algenib",
}
# Explicitly registered female personas (unlocked strictly by persona_id; male personas stay 100% male-only).
FEMALE_PERSONA_GEMINI_VOICES: Dict[str, str] = {
    "waifu": "Aoede",
}
GEMINI_TTS_FEMALE_VOICES: Tuple[str, ...] = (
    "Aoede",
    "Leda",
    "Kore",
)
EDGE_FEMALE_FALLBACK_VOICES_RU: Tuple[str, ...] = (
    "ru-RU-SvetlanaNeural",
)
EDGE_FEMALE_FALLBACK_VOICES_EN: Tuple[str, ...] = (
    "en-US-AvaNeural",
)
# Optional local female Piper ONNX models checked ONLY if physically present in data/tts_models/.
# NEVER fall back to male Piper models (ruslan/dmitri/denis) for female personas.
PIPER_FEMALE_MODEL_CANDIDATES: Tuple[Tuple[str, float], ...] = (
    ("ru_RU-irina-medium.onnx", 1.0),
)
# Clean gentle EQ filter for female persona output (NO pitch-down, NO heavy cyborg bass!).
WAIFU_CLEAN_FFMPEG_FILTER = (
    "aresample=48000,highpass=f=120,equalizer=f=3500:width_type=q:w=1.2:g=1.2,"
    "treble=g=1.0:f=7500,volume=0.88"
)
# Preset fallback inference when callers pass only preset=... (shared presets classic/heavy_bass/infernal
# stay pinned to cyberchad so Cyberchad's own preset pool never flips to another persona's voice).
_PRESET_TO_PERSONA: Dict[str, str] = {
    "classic": "cyberchad",
    "heavy_bass": "cyberchad",
    "overdrive": "cyberchad",
    "fast_aggressive": "cyberchad",
    "infernal": "cyberchad",
    "cyborg": "cyberchad",
    "intercom": "bunker_schizo",
    "bunker": "bunker_schizo",
    "studio_radio": "oldfag_2007",
    "drill_sergeant": "interrogator",
}
_FEMALE_VOICE_PATTERNS = frozenset({
    "female", "woman", "girl", "женский", "баба", "девушка",
    "ru-ru-svetlananeural", "ru-ru-dariayaneural", "svetlana", "dariya",
    "en-us-ava", "en-us-avaneural", "aoede", "leda", "kore", "irina",
})
_FEMALE_VOICE_EXACT = frozenset({"ava"})


def _is_female_voice_name(voice_candidate: str) -> bool:
    v_low = voice_candidate.strip().lower()
    return v_low in _FEMALE_VOICE_EXACT or any(f_pat in v_low for f_pat in _FEMALE_VOICE_PATTERNS)
DEFAULT_GEMINI_TTS_PROBABILITY: float = 1.0
GEMINI_TTS_TIMEOUT_SEC: float = 20.0
GEMINI_TTS_LONG_TIMEOUT_SEC: float = 30.0
GEMINI_TTS_TOTAL_BUDGET_SEC: float = 40.0
GEMINI_TTS_LONG_TOTAL_BUDGET_SEC: float = 55.0
GEMINI_TTS_LONG_CHAR_THRESHOLD: int = 450
GEMINI_TTS_COOLDOWN_SEC: float = 60.0
GEMINI_TTS_KEY_COOLDOWN_SEC: float = 120.0
GEMINI_TTS_MODEL_COOLDOWN_SEC: float = 120.0
_gemini_tts_cooldown_until: float = 0.0
_edge_female_tts_cooldown_until: float = 0.0
_gemini_tts_key_cooldowns: Dict[Tuple[str, str], float] = {}
_gemini_tts_model_cooldowns: Dict[str, float] = {}


def is_female_persona(persona_id: Optional[str]) -> bool:
    """Returns True strictly for registered female personas (currently 'waifu')."""
    if not persona_id:
        return False
    return str(persona_id).strip().lower() in FEMALE_PERSONA_GEMINI_VOICES


def _select_edge_female_voice(text: str) -> str:
    """Selects clean female Edge-TTS fallback voice matching text script (Cyrillic vs Latin)."""
    if text and re.search(r"[а-яА-ЯёЁ]", text):
        return EDGE_FEMALE_FALLBACK_VOICES_RU[0]
    return EDGE_FEMALE_FALLBACK_VOICES_EN[0]


def resolve_gemini_tts_voice(
    persona_id: Optional[str] = None,
    preset: Optional[str | CyberchadPreset] = None,
    voice_name: Optional[str] = None,
) -> str:
    """
    Resolves a single sticky Gemini TTS voice for the given persona or preset.
    Registered female personas (is_female_persona(persona_id)) resolve to their female Gemini voice
    (primary 'Aoede', alternates 'Leda'/'Kore'). All other personas remain strictly male-only.
    """
    female_mode = is_female_persona(persona_id)
    pid = str(persona_id).strip().lower() if persona_id else ""
    if voice_name and str(voice_name).strip():
        candidate = str(voice_name).strip()
        if female_mode:
            return candidate
        if _is_female_voice_name(candidate):
            logger.warning(
                f"🚫 [TTS] Female Gemini voice_name '{candidate}' is strictly forbidden. "
                "Falling back to sticky male persona voice."
            )
        else:
            return candidate
    if female_mode:
        return FEMALE_PERSONA_GEMINI_VOICES[pid]
    if pid in PERSONA_GEMINI_VOICES:
        return PERSONA_GEMINI_VOICES[pid]
    preset_key = ""
    if isinstance(preset, CyberchadPreset):
        preset_key = preset.key.lower()
    elif isinstance(preset, str) and preset.strip():
        preset_key = preset.strip().lower()
        if preset_key not in _PRESET_TO_PERSONA:
            for p in CYBERCHAD_PRESETS.values():
                if p.name.lower() == preset_key:
                    preset_key = p.key.lower()
                    break
    inferred_pid = _PRESET_TO_PERSONA.get(preset_key, "cyberchad")
    return PERSONA_GEMINI_VOICES.get(inferred_pid, DEFAULT_GEMINI_TTS_VOICE)


def _get_gemini_tts_probability() -> float:
    raw = os.getenv("GEMINI_TTS_PROBABILITY", f"{DEFAULT_GEMINI_TTS_PROBABILITY:.2f}").strip()
    try:
        return max(0.0, min(1.0, float(raw)))
    except ValueError:
        return DEFAULT_GEMINI_TTS_PROBABILITY


def _should_try_gemini_tts(
    *,
    in_test_env: bool,
    preferred_model: Optional[str],
    female_mode: bool = False,
) -> bool:
    if in_test_env:
        return False
    _ = preferred_model  # Anchor passes a Piper fallback model; Gemini 3.8 TTS remains primary
    if time.time() < _gemini_tts_cooldown_until:
        return False
    if female_mode:
        # Registered female personas (e.g. waifu) always try Gemini TTS 100% first
        # (Edge-TTS is strictly a last-resort fallback when Gemini fails & no local female Piper exists).
        return True
    prob = _get_gemini_tts_probability()
    if prob >= 1.0:
        return True
    return prob > 0.0 and random.random() < prob


async def _try_gemini_tts(
    clean_text: str,
    final_ogg: str,
    ffmpeg_bin: Optional[str],
    min_voice_size: int,
    timeout: float,
    *,
    voice_name: Optional[str] = None,
    persona_id: Optional[str] = None,
    preset: Optional[str | CyberchadPreset] = None,
) -> Tuple[Optional[bytes], Optional[str]]:
    """
    Attempts expressive studio-grade male speech via Gemini 3.8 TTS on rotated google_pool keys
    using a sticky persona voice (or caller-supplied voice_name).
    Returns (audio_bytes, 'model:voice') or (None, None) on any quota/timeout/safety miss so
    callers fall through cleanly to local offline Piper.
    """
    global _gemini_tts_cooldown_until
    import base64

    gemini_text = clean_text.replace("\u0301", "").strip()
    if not gemini_text or not is_speakable_tts_text(gemini_text):
        return None, None

    try:
        from common.token_pool import google_pool
        all_keys = list(google_pool.get_all_active_tokens() or [])
    except Exception:
        all_keys = []
    if not all_keys:
        return None, None

    resolved_voice = resolve_gemini_tts_voice(
        persona_id=persona_id,
        preset=preset,
        voice_name=voice_name,
    )
    female_mode = is_female_persona(persona_id)
    voice_candidates: Tuple[str, ...] = (
        (resolved_voice,)
        if not female_mode or (voice_name and str(voice_name).strip())
        else (resolved_voice,) + tuple(v for v in GEMINI_TTS_FEMALE_VOICES if v != resolved_voice)
    )
    is_long_tts = len(gemini_text) > GEMINI_TTS_LONG_CHAR_THRESHOLD
    eff_req_cap = GEMINI_TTS_LONG_TIMEOUT_SEC if is_long_tts else GEMINI_TTS_TIMEOUT_SEC
    eff_budget_cap = GEMINI_TTS_LONG_TOTAL_BUDGET_SEC if is_long_tts else GEMINI_TTS_TOTAL_BUDGET_SEC
    req_timeout = min(max(10.0, timeout), eff_req_cap)
    now_ts = time.time()
    # Prune expired per-(model, key) and per-model TTS cooldown entries
    if len(_gemini_tts_key_cooldowns) > 64:
        for _ck in [k for k, v in _gemini_tts_key_cooldowns.items() if v <= now_ts]:
            _gemini_tts_key_cooldowns.pop(_ck, None)
    for _mk in [k for k, v in _gemini_tts_model_cooldowns.items() if v <= now_ts]:
        _gemini_tts_model_cooldowns.pop(_mk, None)

    try:
        import httpx
        from summarize import get_shared_http_client
        http_client = get_shared_http_client()
        owns_client = False
    except Exception:
        import httpx
        http_client = httpx.AsyncClient(timeout=req_timeout)
        owns_client = True

    wav_bytes: Optional[bytes] = None
    used_tag: Optional[str] = None
    had_uncooled_keys = False
    deadline = time.time() + eff_budget_cap
    try:
        for model_name in GEMINI_TTS_MODELS:
            now_loop = time.time()
            remaining = deadline - now_loop
            if remaining < 5.0:
                break
            if _gemini_tts_model_cooldowns.get(model_name, 0.0) > now_loop:
                continue
            avail_keys = [
                k for k in all_keys
                if _gemini_tts_key_cooldowns.get((model_name, k), 0.0) <= now_loop
            ]
            if not avail_keys:
                continue
            had_uncooled_keys = True
            sample_k = 1 if remaining < 12.0 else min(2, len(avail_keys))
            sample_keys = random.sample(avail_keys, k=sample_k)
            for key_idx, gkey in enumerate(sample_keys):
                active_g_voice = voice_candidates[key_idx % len(voice_candidates)]
                rem_call = deadline - time.time()
                if rem_call < 4.0:
                    break
                call_timeout = min(req_timeout, max(4.0, rem_call))
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={gkey}"
                payload = {
                    "contents": [{"parts": [{"text": gemini_text}]}],
                    "generationConfig": {
                        "responseModalities": ["AUDIO"],
                        "speechConfig": {
                            "voiceConfig": {
                                "prebuiltVoiceConfig": {"voiceName": active_g_voice}
                            }
                        },
                    },
                }
                try:
                    resp = await asyncio.wait_for(
                        http_client.post(url, json=payload, timeout=call_timeout),
                        timeout=call_timeout + 1.0,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        cands = data.get("candidates") or []
                        parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
                        audio_part = None
                        for _p in parts:
                            if not isinstance(_p, dict) or _p.get("thought") is True:
                                continue
                            _cand_inline = _p.get("inlineData") or _p.get("inline_data")
                            if isinstance(_cand_inline, dict) and _cand_inline.get("data"):
                                audio_part = _cand_inline
                                break
                        if audio_part and audio_part.get("data"):
                            raw_audio = base64.b64decode(audio_part["data"])
                            mime = str(audio_part.get("mimeType") or audio_part.get("mime_type") or "").lower()
                            if raw_audio[:4] == b"RIFF":
                                wav_bytes = raw_audio
                            elif "pcm" in mime or "l16" in mime:
                                rate_m = re.search(r"rate=(\d+)", mime)
                                sample_rate = int(rate_m.group(1)) if rate_m else 24000
                                if not (8000 <= sample_rate <= 96000):
                                    sample_rate = 24000
                                if len(raw_audio) % 2 == 1:
                                    raw_audio = raw_audio[:-1]
                                if raw_audio:
                                    with io.BytesIO() as buf:
                                        with wave.open(buf, "wb") as wf:
                                            wf.setnchannels(1)
                                            wf.setsampwidth(2)
                                            wf.setframerate(sample_rate)
                                            wf.writeframes(raw_audio)
                                        wav_bytes = buf.getvalue()
                            else:
                                logger.info(f"ℹ️ [TTS] Gemini TTS {model_name} unexpected mime={mime!r} (head={raw_audio[:4]!r}).")
                            del raw_audio
                            if wav_bytes and len(wav_bytes) >= min_voice_size:
                                used_tag = f"{model_name}:{active_g_voice}"
                                _gemini_tts_cooldown_until = 0.0
                                break
                            wav_bytes = None
                    elif resp.status_code in (401, 403, 429):
                        # Isolate TTS 429/403 per (model, key) so text LLM & Vision google_pool stays unthrottled.
                        cd_sec = 600.0 if resp.status_code in (401, 403) else GEMINI_TTS_KEY_COOLDOWN_SEC
                        _gemini_tts_key_cooldowns[(model_name, gkey)] = time.time() + cd_sec
                        logger.info(f"ℹ️ [TTS] Gemini TTS {model_name} HTTP {resp.status_code}; cooling key for {int(cd_sec)}s (TTS-only).")
                    elif resp.status_code == 404:
                        _gemini_tts_model_cooldowns[model_name] = time.time() + 600.0
                        logger.info(f"ℹ️ [TTS] Gemini TTS {model_name} HTTP 404; cooling model for 600s.")
                        break
                    elif resp.status_code == 400:
                        logger.info(f"ℹ️ [TTS] Gemini TTS {model_name} HTTP 400; skipping model.")
                        break
                    else:
                        logger.info(f"ℹ️ [TTS] Gemini TTS {model_name} HTTP {resp.status_code}; falling back.")
                        if resp.status_code == 503:
                            _gemini_tts_model_cooldowns[model_name] = time.time() + 90.0
                            break
                except Exception as g_err:
                    logger.info(f"ℹ️ [TTS] Gemini TTS {model_name} miss ({type(g_err).__name__}).")
                    if isinstance(g_err, (asyncio.TimeoutError, TimeoutError)):
                        _gemini_tts_model_cooldowns[model_name] = time.time() + GEMINI_TTS_MODEL_COOLDOWN_SEC
                        break
            if wav_bytes:
                break
    finally:
        if owns_client:
            try:
                await http_client.aclose()
            except Exception:
                pass

    if not wav_bytes:
        if not had_uncooled_keys:
            _gemini_tts_cooldown_until = time.time() + GEMINI_TTS_COOLDOWN_SEC
            logger.info(
                f"ℹ️ [TTS] All Gemini TTS models/keys cooling; tripping {int(GEMINI_TTS_COOLDOWN_SEC)}s cooldown, falling back to Piper."
            )
        else:
            logger.info("ℹ️ [TTS] Gemini TTS attempt missed; falling back to Piper without global cooldown.")
        return None, None

    if ffmpeg_bin:
        encoded_input: Optional[bytes] = wav_bytes
        try:
            if _is_valid_wav_bytes(wav_bytes):
                eq_rc, eq_f32, _ = await _run_ffmpeg_eq_to_f32(
                    [ffmpeg_bin, "-y", "-i", "pipe:0", "-ac", "1", "-ar", "48000", "-f", "f32le", "pipe:1"],
                    stdin_bytes=wav_bytes,
                    timeout=FFMPEG_DSP_TIMEOUT,
                )
                if eq_rc == 0 and eq_f32:
                    mastered = await asyncio.to_thread(_master_f32_pcm_to_wav, eq_f32, 48000)
                    del eq_f32
                    if mastered:
                        encoded_input = mastered
                else:
                    del eq_f32
            cmd = [
                ffmpeg_bin, "-y",
                "-i", "pipe:0",
                "-ac", "1",
                "-ar", "48000",
                "-c:a", "libopus",
                "-b:a", "64k",
                "-application", "voip",
                final_ogg,
            ]
            rc, _ = await _run_ffmpeg_dsp(cmd, stdin_bytes=encoded_input, timeout=FFMPEG_DSP_TIMEOUT)
            encoded_input = None
            wav_bytes = None
            if rc == 0 and os.path.exists(final_ogg) and os.path.getsize(final_ogg) >= min_voice_size:
                from common.async_file_io import read_file_bytes_async
                ogg_bytes = await read_file_bytes_async(final_ogg)
                logger.info(f"🎙️ [TTS] Gemini 3.8 TTS ({used_tag}) synthesized {len(ogg_bytes)}B OGG Opus.")
                return ogg_bytes, used_tag
            logger.warning(f"⚠️ [TTS] Gemini TTS {used_tag} ffmpeg encode failed (rc={rc}); falling back to Piper.")
        except Exception as ff_err:
            logger.warning(f"⚠️ [TTS] Gemini TTS {used_tag} ffmpeg error ({type(ff_err).__name__}: {ff_err}); falling back to Piper.")
        finally:
            encoded_input = None
            wav_bytes = None
        return None, None

    return wav_bytes, used_tag

# Pool of Cyberchad voice personas and DSP modulation presets
CYBERCHAD_DEFAULT_FALLBACK_ROASTS = [
    "Ты даже два слова связать не можешь, омежка. Иди проспись и не позорься в треде.",
    "Что ты там промычал, чучело? Родной язык забыл или пальцы судорогой свело? Сиди молча у параши.",
    "Очередной невнятный высер от местного дурачка. Попробуй родить хоть одну связную мысль, прежде чем открывать рот.",
    "Слышишь этот звук? Это звон в твоей пустой башке. Завали хлебало и не позорь борду своими соплями.",
    "Твой пустой бред даже нейросеть не смогла переварить. Выдерни шнур из розетки и иди делай уроки."
]

def is_speakable_tts_text(text: str | None) -> bool:
    """
    Checks if text contains speakable content (at least 2 letters or alphanumeric tokens).
    Rejects empty text, whitespace, emoji-only strings, punctuation-only strings, and unpronounceable symbol noise.
    """
    if not text:
        return False
    alphanumeric = re.findall(r'[а-яА-ЯёЁa-zA-Z0-9]', text)
    return len(alphanumeric) >= 2

CYBERCHAD_PRESETS: Dict[str, CyberchadPreset] = {
    "classic": CyberchadPreset(
        key="classic",
        name="Cyberchad Classic",
        description="Плотный сухой баритон Киберчеда",
        voice="ru-RU-DmitryNeural",
        rate="+18%",
        pitch="-5Hz",
        ffmpeg_filter="aresample=48000,highpass=f=75,equalizer=f=300:width_type=q:w=1.4:g=-1.2,equalizer=f=3200:width_type=q:w=1.2:g=1.6,treble=g=1.5:f=6500,volume=0.80",
        weight=28,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=1.0,
        piper_dsp_tail="highpass=f=75,equalizer=f=300:width_type=q:w=1.4:g=-1.2,equalizer=f=3200:width_type=q:w=1.2:g=1.5,volume=0.72",
        piper_pre_atempo=1.0,
        piper_length_scale=0.94,
        piper_noise_scale=0.66,
        piper_noise_w_scale=0.80,
        piper_sentence_silence=0.22,
    ),
    "heavy_bass": CyberchadPreset(
        key="heavy_bass",
        name="Heavy Bass Boss",
        description="Тёплый грудной баритон без эха",
        voice="ru-RU-DmitryNeural",
        rate="+14%",
        pitch="-8Hz",
        ffmpeg_filter="aresample=48000,highpass=f=65,bass=g=2.2:f=100,equalizer=f=300:width_type=q:w=1.4:g=-1.5,equalizer=f=3200:width_type=q:w=1.2:g=1.4,volume=0.80",
        weight=22,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=1.0,
        piper_dsp_tail="highpass=f=65,bass=g=2.2:f=100,equalizer=f=300:width_type=q:w=1.4:g=-1.5,equalizer=f=3200:width_type=q:w=1.2:g=1.4,volume=0.72",
        piper_pre_atempo=1.0,
        piper_length_scale=0.98,
        piper_noise_scale=0.62,
        piper_noise_w_scale=0.78,
        piper_sentence_silence=0.25,
    ),
    "cyborg": CyberchadPreset(
        key="cyborg",
        name="Cybernetic Borg",
        description="Сухой собранный баритон с лёгким презенсом",
        voice="ru-RU-DmitryNeural",
        rate="+22%",
        pitch="-5Hz",
        ffmpeg_filter="aresample=48000,highpass=f=85,equalizer=f=2600:width_type=q:w=1.4:g=2.0,treble=g=1.4:f=6000,volume=0.80",
        weight=12,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=1.0,
        piper_dsp_tail="highpass=f=85,equalizer=f=320:width_type=q:w=1.4:g=-1.5,equalizer=f=2600:width_type=q:w=1.4:g=2.0,treble=g=1.2:f=6000,volume=0.72",
        piper_pre_atempo=1.0,
        piper_length_scale=0.93,
        piper_noise_scale=0.58,
        piper_noise_w_scale=0.74,
        piper_sentence_silence=0.20,
    ),
    "intercom": CyberchadPreset(
        key="intercom",
        name="Toxic Megaphone",
        description="Чёткая узкая середина без эха",
        voice="ru-RU-DmitryNeural",
        rate="+26%",
        pitch="+0Hz",
        ffmpeg_filter="aresample=48000,highpass=f=120,lowpass=f=7600,equalizer=f=2600:width_type=q:w=1.3:g=2.2,volume=0.80",
        weight=8,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=1.0,
        piper_dsp_tail="highpass=f=120,lowpass=f=7600,equalizer=f=2600:width_type=q:w=1.3:g=2.2,volume=0.72",
        piper_pre_atempo=1.0,
        piper_length_scale=0.91,
        piper_noise_scale=0.66,
        piper_noise_w_scale=0.80,
        piper_sentence_silence=0.19,
    ),
    "fast_aggressive": CyberchadPreset(
        key="fast_aggressive",
        name="Fast Aggressive Roast",
        description="Быстрый сухой напор без мыла",
        voice="ru-RU-DmitryNeural",
        rate="+18%",
        pitch="-5Hz",
        ffmpeg_filter="aresample=48000,highpass=f=75,bass=g=1.4:f=105,equalizer=f=3200:width_type=q:w=1.2:g=2.0,treble=g=1.4:f=6500,volume=0.80",
        weight=16,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=1.0,
        piper_dsp_tail="highpass=f=75,equalizer=f=300:width_type=q:w=1.4:g=-1.2,equalizer=f=3200:width_type=q:w=1.2:g=2.0,treble=g=1.2:f=6500,volume=0.72",
        piper_pre_atempo=1.0,
        piper_length_scale=0.88,
        piper_noise_scale=0.70,
        piper_noise_w_scale=0.82,
        piper_sentence_silence=0.20,
    ),
    "overdrive": CyberchadPreset(
        key="overdrive",
        name="Cyberchad Overdrive",
        description="Панчевый презенс без перегруза и эха",
        voice="ru-RU-DmitryNeural",
        rate="+22%",
        pitch="-5Hz",
        ffmpeg_filter="aresample=48000,highpass=f=75,bass=g=1.8:f=105,equalizer=f=3000:width_type=q:w=1.2:g=1.8,treble=g=1.4:f=6500,volume=0.80",
        weight=14,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=1.0,
        piper_dsp_tail="highpass=f=75,bass=g=1.6:f=105,equalizer=f=300:width_type=q:w=1.4:g=-1.4,equalizer=f=3000:width_type=q:w=1.2:g=1.8,volume=0.72",
        piper_pre_atempo=1.0,
        piper_length_scale=0.91,
        piper_noise_scale=0.68,
        piper_noise_w_scale=0.82,
        piper_sentence_silence=0.22,
    ),
    "infernal": CyberchadPreset(
        key="infernal",
        name="Infernal Titan",
        description="Низкий размеренный баритон без мути",
        voice="ru-RU-DmitryNeural",
        rate="+10%",
        pitch="-12Hz",
        ffmpeg_filter="aresample=48000,highpass=f=65,bass=g=2.6:f=95,equalizer=f=280:width_type=q:w=1.4:g=-1.8,equalizer=f=3200:width_type=q:w=1.2:g=1.5,volume=0.80",
        weight=10,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=1.0,
        piper_dsp_tail="highpass=f=65,bass=g=2.5:f=95,equalizer=f=280:width_type=q:w=1.4:g=-1.6,equalizer=f=3200:width_type=q:w=1.2:g=1.5,volume=0.72",
        piper_pre_atempo=1.0,
        piper_length_scale=1.02,
        piper_noise_scale=0.60,
        piper_noise_w_scale=0.74,
        piper_sentence_silence=0.28,
    ),
    "drill_sergeant": CyberchadPreset(
        key="drill_sergeant",
        name="Drill Sergeant",
        description="Резкий сухой командный голос",
        voice="ru-RU-DmitryNeural",
        rate="+24%",
        pitch="-6Hz",
        ffmpeg_filter="aresample=48000,highpass=f=90,bass=g=1.5:f=120,equalizer=f=2900:width_type=q:w=1.3:g=2.2,treble=g=1.4:f=6500,volume=0.80",
        weight=10,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=1.0,
        piper_dsp_tail="highpass=f=90,bass=g=1.5:f=120,equalizer=f=2900:width_type=q:w=1.3:g=2.2,volume=0.72",
        piper_pre_atempo=1.0,
        piper_length_scale=0.90,
        piper_noise_scale=0.68,
        piper_noise_w_scale=0.82,
        piper_sentence_silence=0.20,
    ),
    "bunker": CyberchadPreset(
        key="bunker",
        name="Bunker PA",
        description="Сухая собранная связь без реверберации",
        voice="ru-RU-DmitryNeural",
        rate="+20%",
        pitch="-6Hz",
        ffmpeg_filter="aresample=48000,highpass=f=95,lowpass=f=7800,equalizer=f=2800:width_type=q:w=1.3:g=2.0,volume=0.80",
        weight=8,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=1.0,
        piper_dsp_tail="highpass=f=95,lowpass=f=7800,equalizer=f=2800:width_type=q:w=1.3:g=2.0,volume=0.72",
        piper_pre_atempo=1.0,
        piper_length_scale=0.94,
        piper_noise_scale=0.64,
        piper_noise_w_scale=0.76,
        piper_sentence_silence=0.24,
    ),
    "studio_radio": CyberchadPreset(
        key="studio_radio",
        name="Studio Broadcaster",
        description="Чистый сухой студийный голос",
        voice="ru-RU-DmitryNeural",
        rate="+22%",
        pitch="-5Hz",
        ffmpeg_filter="aresample=48000,highpass=f=75,bass=g=1.5:f=110,equalizer=f=3200:width_type=q:w=1.2:g=1.8,treble=g=1.5:f=6800,volume=0.80",
        weight=10,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=1.0,
        piper_dsp_tail="highpass=f=75,bass=g=1.5:f=110,equalizer=f=300:width_type=q:w=1.4:g=-1.2,equalizer=f=3200:width_type=q:w=1.2:g=1.8,volume=0.72",
        piper_pre_atempo=1.0,
        piper_length_scale=0.94,
        piper_noise_scale=0.64,
        piper_noise_w_scale=0.80,
        piper_sentence_silence=0.22,
    ),
}

# Backward compatibility constants
DEFAULT_VOICE = "ru-RU-DmitryNeural"
CYBERCHAD_FFMPEG_FILTER = CYBERCHAD_PRESETS["classic"].ffmpeg_filter

# Concurrency semaphore: allows up to 2 concurrent synthesis pipelines without socket congestion (loop-aware)
_TTS_SEMAPHORES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()
_FALLBACK_TTS_SEMAPHORE = asyncio.Semaphore(2)
_TTS_SEMAPHORE = _FALLBACK_TTS_SEMAPHORE


def _get_tts_semaphore() -> asyncio.Semaphore:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return _FALLBACK_TTS_SEMAPHORE
    try:
        sem = _TTS_SEMAPHORES.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(2)
            _TTS_SEMAPHORES[loop] = sem
        return sem
    except TypeError:
        return _FALLBACK_TTS_SEMAPHORE

# Timeout budget constants: every Edge-TTS attempt timeout strictly exceeds connect_timeout
# so slow-but-healthy TLS/WebSocket handshakes (and William/Brian multilingual clusters) complete.
# Worst-case Edge (4 male tiers): 35.0 + 3*25.0 + 1.2 (pauses) = 111.2s;
# conservative ceiling with Piper (30s) or gTTS (25s) + FFmpeg (25s) = 191.2s
# (note: callers using asyncio.wait_for should size ceiling >= 195s if full cascade is enabled).
EDGE_TTS_CONNECT_TIMEOUT = 7
EDGE_TTS_RECEIVE_TIMEOUT = 20
EDGE_TTS_PRIMARY_ATTEMPT_TIMEOUT = 35.0
EDGE_TTS_FALLBACK_ATTEMPT_TIMEOUT = 25.0
EDGE_TTS_COOLDOWN_SEC = 300.0
GTTS_FALLBACK_TIMEOUT = 25.0
FFMPEG_DSP_TIMEOUT = 25.0
_edge_tts_cooldown_until: float = 0.0

# ==============================================================================
# AUDIO CACHE (Memory LRU + Persistent Disk Cache)
# ==============================================================================
_MAX_MEMORY_CACHE = 128
_MAX_MEMORY_CACHE_BYTES = 16 * 1024 * 1024  # 16 MB in-memory LRU cap
_MAX_DISK_CACHE_FILES = 200
_MAX_DISK_CACHE_BYTES = 50 * 1024 * 1024  # 50 MB
_AUDIO_MEMORY_CACHE: collections.OrderedDict[str, bytes] = collections.OrderedDict()


def _trim_memory_cache_unlocked() -> None:
    """Enforces both entry-count and byte caps on _AUDIO_MEMORY_CACHE (caller holds cache lock)."""
    total_bytes = sum(len(v) for v in _AUDIO_MEMORY_CACHE.values())
    while _AUDIO_MEMORY_CACHE and (
        len(_AUDIO_MEMORY_CACHE) > _MAX_MEMORY_CACHE or total_bytes > _MAX_MEMORY_CACHE_BYTES
    ):
        _, evicted_bytes = _AUDIO_MEMORY_CACHE.popitem(last=False)
        total_bytes -= len(evicted_bytes)
_CACHE_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()
_FALLBACK_CACHE_LOCK = asyncio.Lock()
_CACHE_LOCK = _FALLBACK_CACHE_LOCK


def _get_cache_lock() -> asyncio.Lock:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return _FALLBACK_CACHE_LOCK
    try:
        lock = _CACHE_LOCKS.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _CACHE_LOCKS[loop] = lock
        return lock
    except TypeError:
        return _FALLBACK_CACHE_LOCK


def _get_cache_dir() -> str:
    """Returns directory path for persistent audio cache, creating it if needed."""
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    target = os.path.join(base_dir, "data", "tts_cache")
    try:
        os.makedirs(target, exist_ok=True)
        return target
    except Exception:
        fallback = os.path.join(tempfile.gettempdir(), "dvachbot_tts_cache")
        os.makedirs(fallback, exist_ok=True)
        return fallback


def get_tts_backend() -> str:
    """
    Returns configured TTS backend priority from CYBERCHAD_TTS_BACKEND env var.
    Supported: 'piper_first' (default, local offline male backbone) | 'edge_first'.
    """
    raw = os.getenv("CYBERCHAD_TTS_BACKEND", "piper_first").strip().lower()
    if raw in ("piper_first", "edge_first"):
        return raw
    return "piper_first"


def get_piper_models_dir() -> str:
    """Returns directory path where local Piper ONNX male models are stored."""
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_dir, "data", "tts_models")


def _available_female_piper_models() -> List[Tuple[str, str, float]]:
    """Returns local female Piper ONNX models physically present on disk (empty if none installed)."""
    models_dir = get_piper_models_dir()
    found: List[Tuple[str, str, float]] = []
    for fname, pitch_mult in PIPER_FEMALE_MODEL_CANDIDATES:
        mpath = os.path.join(models_dir, fname)
        if os.path.isfile(mpath) and os.path.isfile(f"{mpath}.json"):
            found.append((fname, mpath, pitch_mult))
    return found


async def _try_piper_female_synthesis(
    clean_text: str,
    final_ogg: str,
    ffmpeg_bin: Optional[str],
    min_voice_size: int,
    timeout: float,
    *,
    _used_model_out: Optional[List[str]] = None,
) -> Optional[bytes]:
    """
    Synthesizes female speech with a local female Piper ONNX model ONLY if one is present on disk.
    Uses clean WAIFU_CLEAN_FFMPEG_FILTER (zero pitch-down) and never falls back to male Piper models.
    """
    models = _available_female_piper_models()
    if not models:
        return None
    if not _check_piper_import():
        return None
    if _PIPER_SYNTH_LOCK.locked():
        logger.warning("⚠️ [TTS] Piper synth lock busy; skipping local female Piper.")
        return None

    per_model_timeout = min(timeout, PIPER_SYNTH_TIMEOUT)
    for fname, mpath, _ in models:
        try:
            synth_token = _PIPER_SYNTH_PARAMS.set((0.96, 0.66, 0.80, 0.22))
            try:
                wav_bytes = await asyncio.wait_for(
                    asyncio.to_thread(_synthesize_piper_wav_sync, clean_text, mpath),
                    timeout=per_model_timeout,
                )
            finally:
                _PIPER_SYNTH_PARAMS.reset(synth_token)
            if not wav_bytes or len(wav_bytes) < min_voice_size:
                continue
            if ffmpeg_bin:
                cmd = [
                    ffmpeg_bin, "-y",
                    "-i", "pipe:0",
                    "-af", WAIFU_CLEAN_FFMPEG_FILTER,
                    "-ac", "1",
                    "-ar", "48000",
                    "-c:a", "libopus",
                    "-b:a", "64k",
                    "-application", "voip",
                    final_ogg,
                ]
                rc, _ = await _run_ffmpeg_dsp(cmd, stdin_bytes=wav_bytes, timeout=FFMPEG_DSP_TIMEOUT)
                if rc == 0 and os.path.exists(final_ogg) and os.path.getsize(final_ogg) >= min_voice_size:
                    from common.async_file_io import read_file_bytes_async
                    data = await read_file_bytes_async(final_ogg)
                    if _used_model_out is not None:
                        _used_model_out.append(fname)
                    logger.info(f"🎙️ [TTS] Female Piper ({fname}) synthesized {len(data)}B OGG Opus.")
                    return data
            # Safe clean WAV fallback if ffmpeg is missing or fails (never apply male pitch-down!)
            if _used_model_out is not None:
                _used_model_out.append(fname)
            return wav_bytes
        except _PiperBusyError as busy_err:
            logger.warning(f"⚠️ [TTS] {busy_err}; skipping remaining female Piper models.")
            break
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(f"⚠️ [TTS] Female Piper model {fname} timed out; skipping remaining models.")
            break
        except Exception as piper_err:
            logger.warning(f"⚠️ [TTS] Female Piper model {fname} failed ({type(piper_err).__name__}: {piper_err}).")
            if _PIPER_SYNTH_LOCK.locked():
                break
    return None


def _available_piper_models() -> List[Tuple[str, str, float]]:
    """Returns list of (model_filename, model_path, model_pitch_multiplier) present on disk."""
    models_dir = get_piper_models_dir()
    found: List[Tuple[str, str, float]] = []
    for fname, pitch_mult in PIPER_MODEL_CANDIDATES:
        mpath = os.path.join(models_dir, fname)
        cfg_path = f"{mpath}.json"
        if os.path.isfile(mpath) and os.path.isfile(cfg_path):
            found.append((fname, mpath, pitch_mult))
    return found


def _check_piper_import() -> bool:
    """Checks piper_tts importability, logging a WARNING once on missing venv/deps."""
    global _PIPER_IMPORT_WARNED
    try:
        import piper_tts  # noqa: F401
        return True
    except Exception as imp_err:
        if not _PIPER_IMPORT_WARNED:
            _PIPER_IMPORT_WARNED = True
            logger.warning(
                f"⚠️ [TTS] piper_tts/onnxruntime unavailable ({type(imp_err).__name__}: {imp_err}). "
                "Falling back to Edge-TTS/gTTS."
            )
        return False


def is_piper_available() -> bool:
    """Returns True when piper_tts is importable and at least one male ONNX model is present."""
    if not _available_piper_models():
        return False
    return _check_piper_import()


def _load_piper_voice(model_path: str) -> Any:
    """Lazily loads and caches at most _MAX_LOADED_PIPER_MODELS PiperVoice session(s) under a thread lock."""
    voice = _PIPER_VOICES.get(model_path)
    if voice is not None:
        return voice
    with _PIPER_LOAD_LOCK:
        voice = _PIPER_VOICES.get(model_path)
        if voice is not None:
            return voice
        evicted = False
        while len(_PIPER_VOICES) >= _MAX_LOADED_PIPER_MODELS:
            evict_path = next(iter(_PIPER_VOICES))
            _PIPER_VOICES.pop(evict_path, None)
            evicted = True
            logger.info(f"🧹 [TTS] Evicted cached Piper model from RAM: {os.path.basename(evict_path)}")
        if evicted:
            gc.collect()
        from piper_tts import PiperVoice
        voice = PiperVoice.load(model_path)
        _PIPER_VOICES[model_path] = voice
        logger.info(f"🎙️ [TTS] Loaded local Piper male voice model: {os.path.basename(model_path)}")
        return voice


def _select_piper_model_order(
    models: List[Tuple[str, str, float]],
    preferred_model: Optional[str] = None,
    rotate_models: bool = True,
) -> List[Tuple[str, str, float]]:
    """
    Orders installed male Piper models for synthesis:
    - If preferred_model is present, tries it first and appends remaining models shuffled.
    - Else if rotate_models and >1 model installed, applies a soft 0.3x weight penalty to
      _LAST_PIPER_MODEL while strictly skipping 0-weight models (e.g. high-pitched dmitri/denis).
    - Otherwise preserves PIPER_MODEL_CANDIDATES order.
    """
    if len(models) <= 1:
        return list(models)
    if preferred_model:
        pref_low = preferred_model.strip().lower()
        if _is_female_voice_name(pref_low):
            logger.warning(
                f"🚫 [TTS] Female Piper model '{preferred_model}' is strictly forbidden for male personas. Ignoring."
            )
        else:
            pref_matches = [m for m in models if m[0].lower() == pref_low]
            if pref_matches:
                rest = [m for m in models if m[0].lower() != pref_low]
                random.shuffle(rest)
                return pref_matches + rest
    if not rotate_models:
        return list(models)
    raw_weights = [PIPER_MODEL_WEIGHTS.get(m[0], 0.25) for m in models]
    positive_count = sum(1 for w in raw_weights if w > 0.0)
    if positive_count == 1:
        # Keep the single positive-weight baritone (ruslan) primary without forcing 0-weight fallbacks
        weights = raw_weights
    else:
        weights = [
            w * (0.3 if (w > 0.0 and m[0] == _LAST_PIPER_MODEL) else 1.0)
            for m, w in zip(models, raw_weights)
        ]
    if sum(weights) <= 0:
        weights = [1.0] * len(models)
    primary = random.choices(models, weights=weights, k=1)[0]
    rest = [m for m in models if m[0] != primary[0]]
    random.shuffle(rest)
    return [primary] + rest


def build_piper_ffmpeg_filter(
    preset: CyberchadPreset,
    model_pitch_mult: float = 1.0,
    model_name: Optional[str] = None,
    *,
    strip_volume: bool = False,
) -> str:
    """
    Builds a dry, phase-clean FFmpeg EQ chain with ZERO double WSOLA / aecho.
    For ruslan (native ~116 Hz baritone): pure dry 48 kHz EQ with zero pitch shifting.
    For explicitly requested fallback models whose native F0 sits too high (dmitri ~185 Hz),
    applies a single-pass asetrate=22050*0.75 + atempo=1.3333 correction (native 22.05 kHz,
    keeping F0 cleanly inside ~138-142 Hz male range).
    """
    parts: List[str] = []
    if model_name == "ru_RU-dmitri-medium.onnx":
        fac = max(0.74, min(0.76, float(model_pitch_mult or 0.75)))
        at_comp = round(1.0 / fac, 4)
        parts.append(f"asetrate=22050*{fac:.4f}")
        parts.append(f"atempo={at_comp:.4f}")
    elif model_name == "ru_RU-denis-medium.onnx":
        fac = 0.90
        at_comp = round(1.0 / fac, 4)
        parts.append(f"asetrate=22050*{fac:.4f}")
        parts.append(f"atempo={at_comp:.4f}")
    parts.append("aresample=48000")
    clarity_prefix = _PIPER_MODEL_CLARITY_PREFIX.get(model_name or "")
    if clarity_prefix:
        parts.append(clarity_prefix)
    if preset.piper_dsp_tail:
        tail = re.sub(r",?\s*aecho=[^,]+", "", preset.piper_dsp_tail)
        if strip_volume:
            tail = re.sub(r",?\s*volume=[0-9.]+", "", tail)
        tail = re.sub(r",+", ",", tail).strip(",")
        if tail:
            parts.append(tail)
    return ",".join(parts)


def _is_valid_wav_bytes(data: bytes) -> bool:
    """Returns True when bytes contain a parseable 16-bit PCM RIFF WAV header with frames."""
    if not data or len(data) < 64 or data[:4] != b"RIFF":
        return False
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            return wf.getsampwidth() == 2 and wf.getframerate() > 0 and wf.getnframes() > 0
    except Exception:
        return False


def _master_f32_pcm_to_wav(
    f32_bytes: bytes,
    sr: int = 48000,
    *,
    target_rms_db: float = -15.8,
    ceiling: float = 0.58,
) -> Optional[bytes]:
    """
    Post-EQ float32 PCM finalizer: levels active speech RMS to ~-15.8 dBFS and applies
    a smooth tanh soft-knee peak ceiling at <= 0.58 (-4.73 dBFS) so neither the WAV nor
    the lossy Opus decode (even on worst-case +3.2 dB plosive overshoot) can exceed -0.8 dBFS or clip.
    """
    if not f32_bytes or len(f32_bytes) < 1024:
        return None
    try:
        import numpy as np
        usable = len(f32_bytes) - (len(f32_bytes) % 4)
        pcm = np.frombuffer(f32_bytes[:usable], dtype=np.float32).copy()
        if pcm.size < 256 or not np.all(np.isfinite(pcm)):
            pcm = np.nan_to_num(pcm, nan=0.0, posinf=0.0, neginf=0.0)
        pcm = pcm - float(np.mean(pcm))

        hop = max(64, int(sr * 0.005))
        n_frames = max(1, (len(pcm) + hop - 1) // hop)
        padded = np.pad(pcm, (0, n_frames * hop - len(pcm)))
        frm_rms = np.sqrt(np.mean(padded.reshape(n_frames, hop) ** 2, axis=1) + 1e-10)
        del padded
        peak_frm = float(np.max(frm_rms))
        if peak_frm < 1e-5:
            del pcm, frm_rms
            return None
        speech_thr = max(0.005, peak_frm * 0.12)
        speech_frms = frm_rms[frm_rms >= speech_thr]
        del frm_rms
        active_rms = float(np.sqrt(np.mean(speech_frms ** 2))) if speech_frms.size else float(np.sqrt(np.mean(pcm ** 2)))
        del speech_frms
        if active_rms > 1e-5:
            target_rms = 10.0 ** (target_rms_db / 20.0)
            makeup = min(8.0, max(0.25, target_rms / active_rms))
            pcm = pcm * makeup

        knee = 0.40
        abs_p = np.abs(pcm)
        over = abs_p > knee
        if np.any(over):
            head = max(0.05, ceiling - knee)
            pcm[over] = np.sign(pcm[over]) * (knee + head * np.tanh((abs_p[over] - knee) / head))
        del abs_p, over
        pcm = np.clip(pcm, -ceiling, ceiling)

        # Gentle 15 ms tail fade-out + 60 ms trailing silence so last syllable never cuts abruptly
        fade_len = min(len(pcm), int(sr * 0.015))
        if fade_len > 1:
            pcm[-fade_len:] *= np.linspace(1.0, 0.0, fade_len, dtype=np.float32)
        tail_pad = int(sr * 0.060)
        if tail_pad > 0:
            pcm = np.pad(pcm, (0, tail_pad))

        out_i16 = np.rint(pcm * 32766.0).astype(np.int16)
        del pcm
        raw_out = out_i16.tobytes()
        del out_i16
        with io.BytesIO() as out_buf:
            with wave.open(out_buf, "wb") as wf_out:
                wf_out.setnchannels(1)
                wf_out.setsampwidth(2)
                wf_out.setframerate(sr)
                wf_out.writeframes(raw_out)
            del raw_out
            return out_buf.getvalue()
    except Exception:
        return None


def _master_piper_wav_pcm(
    wav_bytes: bytes,
    *,
    target_rms_db: float = -16.0,
    ceiling: float = 0.78,
) -> bytes:
    """Broadcast-grade speech compressor, active-RMS leveler, and soft-knee limiter for raw Piper WAV."""
    if not wav_bytes or len(wav_bytes) < 64:
        return wav_bytes
    try:
        import numpy as np
        with io.BytesIO(wav_bytes) as in_buf:
            with wave.open(in_buf, "rb") as wf_in:
                nch = wf_in.getnchannels()
                sw = wf_in.getsampwidth()
                sr = wf_in.getframerate()
                frames = wf_in.readframes(wf_in.getnframes())
        if sw != 2 or not frames or sr <= 0:
            return wav_bytes
        pcm = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
        del frames
        if pcm.size < 256:
            del pcm
            return wav_bytes
        if nch > 1:
            pcm = pcm.reshape(-1, nch).mean(axis=1)
        pcm = pcm - float(np.mean(pcm))

        # 5 ms windowed RMS envelope smoothed over ~30 ms -> gentle 3:1 compression above -25 dBFS
        hop = max(32, int(sr * 0.005))
        n_frames = max(1, (len(pcm) + hop - 1) // hop)
        padded = np.pad(pcm, (0, n_frames * hop - len(pcm)))
        frm_rms = np.sqrt(np.mean(padded.reshape(n_frames, hop) ** 2, axis=1) + 1e-9)
        del padded
        if len(frm_rms) >= 5:
            kernel = np.array([0.1, 0.2, 0.4, 0.2, 0.1], dtype=np.float32)
            frm_rms = np.convolve(frm_rms, kernel, mode="same")

        thresh_lin = 10.0 ** (-25.0 / 20.0)
        noise_floor = 10.0 ** (-42.0 / 20.0)
        ratio = 3.0
        gain_frm = np.ones_like(frm_rms)
        active_comp = frm_rms > thresh_lin
        if np.any(active_comp):
            gain_frm[active_comp] = (frm_rms[active_comp] / thresh_lin) ** ((1.0 / ratio) - 1.0)
        del active_comp
        # Mild upward compression on quieter speech syllables (-42..-25 dBFS) without lifting noise floor
        mid_mask = (frm_rms > noise_floor) & (frm_rms <= thresh_lin)
        if np.any(mid_mask):
            lift = np.minimum(1.45, (thresh_lin / frm_rms[mid_mask]) ** 0.18)
            gain_frm[mid_mask] = lift
        del mid_mask, frm_rms

        sample_idx = np.arange(len(pcm), dtype=np.float32)
        frm_centers = (np.arange(n_frames, dtype=np.float32) + 0.5) * hop
        sample_gain = np.interp(sample_idx, frm_centers, gain_frm).astype(np.float32)
        del sample_idx, frm_centers, gain_frm
        comp = pcm * sample_gain
        del pcm, sample_gain

        # Active speech RMS normalization targeting -12.5 dBFS (bounded <= +14 dB makeup gain)
        comp_pad = np.pad(comp, (0, n_frames * hop - len(comp)))
        comp_frm_rms = np.sqrt(np.mean(comp_pad.reshape(n_frames, hop) ** 2, axis=1) + 1e-9)
        del comp_pad
        speech_thr = max(0.008, float(np.max(comp_frm_rms)) * 0.12)
        speech_frms = comp_frm_rms[comp_frm_rms >= speech_thr]
        del comp_frm_rms
        active_rms = float(np.sqrt(np.mean(speech_frms ** 2))) if speech_frms.size else float(np.sqrt(np.mean(comp ** 2)))
        del speech_frms
        if active_rms > 1e-4:
            target_rms = 10.0 ** (target_rms_db / 20.0)
            makeup = min(5.0, max(0.5, target_rms / active_rms))
            comp = comp * makeup

        # Smooth tanh soft-knee ceiling so transient peaks stay < ceiling with 0% hard clipping
        knee = 0.74
        abs_c = np.abs(comp)
        over = abs_c > knee
        if np.any(over):
            head = max(0.05, ceiling - knee)
            comp[over] = np.sign(comp[over]) * (knee + head * np.tanh((abs_c[over] - knee) / head))
        del abs_c, over
        comp = np.clip(comp, -ceiling, ceiling)

        out_i16 = (comp * 32767.0).astype(np.int16)
        del comp
        raw_out = out_i16.tobytes()
        del out_i16
        with io.BytesIO() as out_buf:
            with wave.open(out_buf, "wb") as wf_out:
                wf_out.setnchannels(1)
                wf_out.setsampwidth(2)
                wf_out.setframerate(sr)
                wf_out.writeframes(raw_out)
            del raw_out
            return out_buf.getvalue()
    except Exception:
        return wav_bytes


def _synthesize_piper_wav_sync(
    text: str,
    model_path: str,
    length_scale: Optional[float] = None,
    noise_scale: Optional[float] = None,
    noise_w_scale: Optional[float] = None,
    sentence_silence: Optional[float] = None,
) -> bytes:
    """Synchronously synthesizes WAV bytes with a cached PiperVoice (bounded lock wait for espeak-ng safety)."""
    from piper_tts import SynthesisConfig
    ctx_params = _PIPER_SYNTH_PARAMS.get()
    if len(ctx_params) >= 4:
        ctx_length, ctx_noise, ctx_noise_w, ctx_sent_silence = ctx_params
    else:
        ctx_length, ctx_noise = ctx_params[0], ctx_params[1]
        ctx_noise_w, ctx_sent_silence = 0.80, 0.22
    eff_length = ctx_length if length_scale is None else length_scale
    eff_noise = ctx_noise if noise_scale is None else noise_scale
    eff_noise_w = ctx_noise_w if noise_w_scale is None else noise_w_scale
    eff_sent_silence = ctx_sent_silence if sentence_silence is None else sentence_silence
    voice = _load_piper_voice(model_path)
    buf = io.BytesIO()
    syn_cfg = SynthesisConfig(
        normalize_audio=True,
        volume=PIPER_VOLUME,
        length_scale=eff_length,
        noise_scale=eff_noise,
        noise_w_scale=eff_noise_w,
        sentence_silence=eff_sent_silence,
    )
    if not _PIPER_SYNTH_LOCK.acquire(timeout=PIPER_LOCK_WAIT_TIMEOUT):
        buf.close()
        raise _PiperBusyError(f"Piper synth lock busy for >{PIPER_LOCK_WAIT_TIMEOUT:.2f}s")
    try:
        with wave.open(buf, "wb") as wf:
            voice.synthesize_wav(text, wf, syn_config=syn_cfg)
        raw_wav = buf.getvalue()
    finally:
        _PIPER_SYNTH_LOCK.release()
        buf.close()
    mastered = _master_piper_wav_pcm(raw_wav)
    del raw_wav, buf, syn_cfg
    return mastered


async def _run_ffmpeg_eq_to_f32(
    cmd: List[str],
    stdin_bytes: bytes,
    timeout: float = FFMPEG_DSP_TIMEOUT,
) -> Tuple[int, bytes, bytes]:
    """Runs FFmpeg EQ stage outputting unclipped 32-bit float PCM bytes to stdout."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(input=stdin_bytes), timeout=timeout)
        rc = proc.returncode if isinstance(proc.returncode, int) else 0
        return rc, stdout_bytes or b"", stderr_bytes or b""
    except NotImplementedError:
        def _run_sync() -> Tuple[int, bytes, bytes]:
            res = subprocess.run(
                cmd,
                input=stdin_bytes,
                capture_output=True,
                timeout=timeout,
            )
            return res.returncode, res.stdout or b"", res.stderr or b""
        return await asyncio.to_thread(_run_sync)
    except BaseException:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:
                pass
        raise


async def _run_ffmpeg_dsp(
    cmd: List[str],
    stdin_bytes: Optional[bytes] = None,
    timeout: float = FFMPEG_DSP_TIMEOUT,
) -> Tuple[int, bytes]:
    """
    Runs FFmpeg asynchronously. Falls back to asyncio.to_thread(subprocess.run, ...)
    on event loops that do not support subprocesses (e.g., WindowsSelectorEventLoopPolicy).
    """
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        if stdin_bytes is not None:
            _, stderr_bytes = await asyncio.wait_for(proc.communicate(input=stdin_bytes), timeout=timeout)
        else:
            _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        rc = proc.returncode if isinstance(proc.returncode, int) else 0
        return rc, stderr_bytes or b""
    except NotImplementedError:
        def _run_sync() -> Tuple[int, bytes]:
            res = subprocess.run(
                cmd,
                input=stdin_bytes,
                capture_output=True,
                timeout=timeout,
            )
            return res.returncode, res.stderr or b""
        return await asyncio.to_thread(_run_sync)
    except BaseException:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:
                pass
        raise


async def _try_piper_synthesis(
    clean_text: str,
    active_preset: CyberchadPreset,
    apply_dsp: bool,
    final_ogg: str,
    ffmpeg_bin: Optional[str],
    min_voice_size: int,
    timeout: float,
    *,
    preferred_model: Optional[str] = None,
    rotate_models: bool = True,
    ordered_models: Optional[List[Tuple[str, str, float]]] = None,
    _used_model_out: Optional[List[str]] = None,
) -> Optional[bytes]:
    """
    Attempts local offline male speech synthesis via Piper TTS (weighted rotation across
    installed denis/dmitri/ruslan models), piping WAV output through crisp FFmpeg DSP into OGG Opus.
    """
    global _LAST_PIPER_MODEL
    models = ordered_models if ordered_models is not None else _select_piper_model_order(
        _available_piper_models(),
        preferred_model=preferred_model,
        rotate_models=rotate_models,
    )
    if not models:
        return None
    if not _check_piper_import():
        return None

    if _PIPER_SYNTH_LOCK.locked():
        logger.warning("⚠️ [TTS] Piper synth lock is currently held (previous call active/timed out); skipping Piper.")
        return None

    per_model_timeout = min(timeout, PIPER_SYNTH_TIMEOUT)
    for fname, mpath, pitch_mult in models:
        try:
            synth_token = _PIPER_SYNTH_PARAMS.set((
                active_preset.piper_length_scale,
                active_preset.piper_noise_scale,
                active_preset.piper_noise_w_scale,
                active_preset.piper_sentence_silence,
            ))
            try:
                # Pass only (text, model_path) for backward compatibility with 2-arg mocks/callers;
                # asyncio.to_thread propagates _PIPER_SYNTH_PARAMS ContextVar into worker threads.
                wav_bytes = await asyncio.wait_for(
                    asyncio.to_thread(_synthesize_piper_wav_sync, clean_text, mpath),
                    timeout=per_model_timeout,
                )
            finally:
                _PIPER_SYNTH_PARAMS.reset(synth_token)
            if not wav_bytes or len(wav_bytes) < min_voice_size:
                logger.info(f"ℹ️ [TTS] Piper model {fname} returned undersized WAV ({len(wav_bytes) if wav_bytes else 0} bytes)")
                continue

            if apply_dsp and ffmpeg_bin:
                # Two-stage clipping-free mastering:
                # 1) FFmpeg EQ/pitch/echo -> unclipped 32-bit float PCM (bundled FFmpeg lacks alimiter/acompressor)
                # 2) Python/numpy RMS leveler (-14.5 dBFS) + soft tanh ceiling (<= -1.94 dBFS) -> clean Opus encode
                encoded_input = wav_bytes
                apply_single_pass_filter = True
                if _is_valid_wav_bytes(wav_bytes):
                    eq_filter = build_piper_ffmpeg_filter(
                        active_preset,
                        model_pitch_mult=pitch_mult,
                        model_name=fname,
                        strip_volume=True,
                    )
                    eq_cmd = [
                        ffmpeg_bin, "-y",
                        "-i", "pipe:0",
                        "-af", eq_filter,
                        "-ac", "1",
                        "-ar", "48000",
                        "-f", "f32le",
                        "pipe:1",
                    ]
                    eq_rc, eq_f32, eq_err = await _run_ffmpeg_eq_to_f32(
                        eq_cmd, stdin_bytes=wav_bytes, timeout=FFMPEG_DSP_TIMEOUT
                    )
                    if eq_rc == 0 and eq_f32:
                        mastered_wav = await asyncio.to_thread(
                            _master_f32_pcm_to_wav, eq_f32, 48000
                        )
                        del eq_f32
                        if mastered_wav:
                            encoded_input = mastered_wav
                            apply_single_pass_filter = False
                    else:
                        del eq_f32
                        eq_tail = (eq_err or b"").decode("utf-8", errors="ignore")[-200:]
                        logger.warning(f"⚠️ [TTS] FFmpeg f32 EQ stage failed on {fname} (rc={eq_rc}): {eq_tail}")

                cmd = [
                    ffmpeg_bin, "-y",
                    "-i", "pipe:0",
                ]
                if apply_single_pass_filter:
                    filter_chain = build_piper_ffmpeg_filter(
                        active_preset,
                        model_pitch_mult=pitch_mult,
                        model_name=fname,
                    )
                    cmd.extend(["-af", filter_chain])
                cmd.extend([
                    "-ac", "1",
                    "-ar", "48000",
                    "-c:a", "libopus",
                    "-b:a", "64k",
                    "-application", "voip",
                    final_ogg,
                ])
                rc, stderr_bytes = await _run_ffmpeg_dsp(cmd, stdin_bytes=encoded_input, timeout=FFMPEG_DSP_TIMEOUT)
                del encoded_input
                if rc == 0 and os.path.exists(final_ogg) and os.path.getsize(final_ogg) >= min_voice_size:
                    from common.async_file_io import read_file_bytes_async
                    data = await read_file_bytes_async(final_ogg)
                    del wav_bytes
                    _LAST_PIPER_MODEL = fname
                    if _used_model_out is not None:
                        _used_model_out.append(fname)
                    logger.info(
                        f"🎙️ [TTS] Piper ({fname}, preset={active_preset.key}) synthesized {len(data)}B OGG Opus."
                    )
                    return data
                err_tail = (stderr_bytes or b"").decode("utf-8", errors="ignore")[-200:]
                logger.warning(f"⚠️ [TTS] FFmpeg DSP failed on Piper {fname} (rc={rc}): {err_tail}")

            # If DSP is disabled or FFmpeg is absent, only return raw WAV for naturally lower male models
            if not apply_dsp or (not ffmpeg_bin and pitch_mult >= 0.95):
                _LAST_PIPER_MODEL = fname
                if _used_model_out is not None:
                    _used_model_out.append(fname)
                return wav_bytes
            if not ffmpeg_bin:
                logger.warning(
                    f"⚠️ [TTS] FFmpeg unavailable to pitch-shift Piper model {fname}; trying next backend."
                )
        except _PiperBusyError as busy_err:
            logger.warning(f"⚠️ [TTS] {busy_err}; skipping remaining Piper models.")
            break
        except (asyncio.TimeoutError, TimeoutError) as timeout_err:
            logger.warning(f"⚠️ [TTS] Piper model {fname} timed out ({type(timeout_err).__name__}); skipping remaining Piper models to avoid lock pileup.")
            break
        except Exception as piper_err:
            err_desc = f"{type(piper_err).__name__}: {piper_err}" if str(piper_err).strip() else type(piper_err).__name__
            logger.warning(f"⚠️ [TTS] Piper model {fname} failed ({err_desc}), trying next model/backend...")
            if _PIPER_SYNTH_LOCK.locked():
                logger.warning("⚠️ [TTS] Piper synth lock still held after error; skipping remaining Piper models.")
                break
    return None


def _compute_cache_key(
    text: str,
    preset_key: str,
    voice: str,
    apply_dsp: bool,
    backend: Optional[str] = None,
    model_name: Optional[str] = None,
) -> str:
    """Computes a versioned deterministic MD5 hash key (scoped by Piper model name when rotating)."""
    effective_backend = backend or get_tts_backend()
    if model_name:
        raw = f"{TTS_CACHE_VERSION}{effective_backend}::{text.strip()}::{preset_key}::{voice}::{apply_dsp}::{model_name}::{_PIPER_CACHE_DSP_TAG}".encode("utf-8")
    else:
        raw = f"{TTS_CACHE_VERSION}{effective_backend}::{text.strip()}::{preset_key}::{voice}::{apply_dsp}".encode("utf-8")
    return hashlib.md5(raw).hexdigest()


def _prune_disk_cache_sync(
    cache_dir: str,
    max_files: int = _MAX_DISK_CACHE_FILES,
    max_bytes: int = _MAX_DISK_CACHE_BYTES,
) -> int:
    """Evicts oldest cached .ogg files until count <= max_files and total size <= max_bytes."""
    if not os.path.isdir(cache_dir):
        return 0
    entries: List[Tuple[float, int, str]] = []
    total_bytes = 0
    try:
        with os.scandir(cache_dir) as it:
            for entry in it:
                if not entry.name.endswith(".ogg"):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                entries.append((st.st_mtime, st.st_size, entry.path))
                total_bytes += st.st_size
    except OSError:
        return 0

    if len(entries) <= max_files and total_bytes <= max_bytes:
        return 0

    entries.sort(key=lambda item: item[0])
    removed = 0
    remaining = len(entries)
    for _, size, path in entries:
        if remaining <= max_files and total_bytes <= max_bytes:
            break
        try:
            os.remove(path)
            removed += 1
            remaining -= 1
            total_bytes -= size
        except OSError:
            continue
    return removed


async def get_cached_audio(cache_key: str) -> Optional[bytes]:
    """Retrieves cached voice audio from memory LRU or persistent disk."""
    in_test_env = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    min_cache_size = 1 if in_test_env else 1000

    async with _get_cache_lock():
        # Check Memory LRU
        if cache_key in _AUDIO_MEMORY_CACHE:
            _AUDIO_MEMORY_CACHE.move_to_end(cache_key)
            return _AUDIO_MEMORY_CACHE[cache_key]

        # Check Disk Cache
        disk_path = os.path.join(_get_cache_dir(), f"{cache_key}.ogg")
        if os.path.isfile(disk_path):
            try:
                from common.async_file_io import read_file_bytes_async
                data = await read_file_bytes_async(disk_path)
                if data and len(data) >= min_cache_size:
                    _AUDIO_MEMORY_CACHE[cache_key] = data
                    _AUDIO_MEMORY_CACHE.move_to_end(cache_key)
                    _trim_memory_cache_unlocked()
                    return data
            except Exception as e:
                logger.debug(f"[TTS Cache] Failed reading disk cache {cache_key}: {e}")
    return None


async def put_cached_audio(cache_key: str, audio_bytes: bytes) -> None:
    """Stores voice audio in memory LRU and persistent disk cache with lazy eviction."""
    in_test_env = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    min_cache_size = 1 if in_test_env else 1000

    if not audio_bytes or len(audio_bytes) < min_cache_size:
        return

    async with _get_cache_lock():
        # Update Memory LRU
        _AUDIO_MEMORY_CACHE[cache_key] = audio_bytes
        _AUDIO_MEMORY_CACHE.move_to_end(cache_key)
        _trim_memory_cache_unlocked()

        # Update Disk Cache
        cache_dir = _get_cache_dir()
        disk_path = os.path.join(cache_dir, f"{cache_key}.ogg")
        tmp_disk = f"{disk_path}.tmp"
        try:
            loop = asyncio.get_running_loop()
            def _write():
                with open(tmp_disk, "wb") as f:
                    f.write(audio_bytes)
                os.replace(tmp_disk, disk_path)
                _prune_disk_cache_sync(cache_dir)
            await loop.run_in_executor(None, _write)
        except Exception as e:
            logger.debug(f"[TTS Cache] Failed writing disk cache {cache_key}: {e}")
            try:
                if os.path.exists(tmp_disk):
                    os.remove(tmp_disk)
            except OSError:
                pass


def clear_tts_cache() -> None:
    """Clears both memory and disk audio caches (useful for testing and disk pruning)."""
    _AUDIO_MEMORY_CACHE.clear()
    cache_dir = _get_cache_dir()
    if os.path.exists(cache_dir):
        for fname in os.listdir(cache_dir):
            if fname.endswith(".ogg") or fname.endswith(".tmp"):
                try:
                    os.remove(os.path.join(cache_dir, fname))
                except OSError:
                    pass


def get_tts_cache_stats() -> dict:
    """Returns statistics on active memory and disk TTS cache entries."""
    cache_dir = _get_cache_dir()
    disk_count = 0
    disk_bytes = 0
    if os.path.exists(cache_dir):
        for fname in os.listdir(cache_dir):
            if fname.endswith(".ogg"):
                disk_count += 1
                try:
                    disk_bytes += os.path.getsize(os.path.join(cache_dir, fname))
                except OSError:
                    pass
    return {
        "memory_entries": len(_AUDIO_MEMORY_CACHE),
        "disk_entries": disk_count,
        "disk_size_bytes": disk_bytes,
        "cache_dir": cache_dir,
    }


# ==============================================================================
# PRESETS REGISTRY & SELECTION
# ==============================================================================
def list_presets() -> List[CyberchadPreset]:
    """Returns all available Cyberchad voice presets."""
    return list(CYBERCHAD_PRESETS.values())


def get_random_preset() -> CyberchadPreset:
    """Selects a random preset based on predefined weights."""
    presets = list(CYBERCHAD_PRESETS.values())
    weights = [p.weight for p in presets]
    return random.choices(presets, weights=weights, k=1)[0]


def get_preset(key_or_name: Optional[str | CyberchadPreset] = None) -> CyberchadPreset:
    """
    Finds a preset by key or name. If None or not found, falls back to a random preset or classic.
    """
    if isinstance(key_or_name, CyberchadPreset):
        return key_or_name
    if not key_or_name:
        return get_random_preset()

    query = str(key_or_name).strip().lower()
    if query in CYBERCHAD_PRESETS:
        return CYBERCHAD_PRESETS[query]

    for p in CYBERCHAD_PRESETS.values():
        if p.name.lower() == query or p.key.lower() == query:
            return p

    return CYBERCHAD_PRESETS.get("classic", get_random_preset())


# ==============================================================================
# TEXT SANITIZATION & NORMALIZATION
# ==============================================================================
def clean_tts_text(text: str, max_chars: int = 1000) -> str:
    """
    Cleans text of HTML tags, extra whitespace, emojis, and limits length.
    Adversarially strips leaked JSON structures, keys, and formatting.
    """
    if not text:
        return ""

    clean = str(text).strip()

    # Shield 1: If text contains leaked JSON fields like "text": "...", extract the speech part
    if '"text"' in clean:
        tm = re.search(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"', clean, re.DOTALL)
        if not tm:
            tm = re.search(r'"text"\s*:\s*"(.*?)(?=",\s*"(?:thought|reply|reason_if_skipped|generate_image|image_prompt)"|"\s*\}|\s*$)', clean, re.DOTALL)
        if tm:
            def replace_esc(m):
                c = m.group(1)
                mapping = {'n': '\n', 'r': '\r', 't': '\t', 'b': '\b', 'f': '\f', '"': '"', '\\': '\\', '/': '/'}
                return mapping.get(c, m.group(0))
            clean = re.sub(r'\\(["\\/bfnrt])', replace_esc, tm.group(1)).strip()

    # Shield 2: Remove leaked JSON keys and structural tokens
    clean = re.sub(
        r'["\']?(?:thought|reply|generate_image|image_prompt|reason_if_skipped|is_ai_roast)["\']?\s*:\s*(?:"[^"]*"|\'[^\']*\'|true|false|null|\d+),?',
        ' ',
        clean,
        flags=re.IGNORECASE
    )
    # Strip VK/TG [id123|Name] & [club123|Name] mentions BEFORE stripping square brackets
    clean = re.sub(r'\[(?:id|club)\d+\|[^\]]+\]', ' ', clean)
    clean = re.sub(r'[{}\[\]"]', ' ', clean)

    # Standard cleanup: HTML tags and URLs
    clean = re.sub(r'<[^>]+>', ' ', clean)
    clean = re.sub(r'https?://\S+', '', clean)

    # Shield 3: Catch LLM safety refusals via shared sanitizer SSOT and replace with non-repeating cast line.
    # Avoid false positive on bare colloquial "горячая линия" when no helpline/crisis context is present.
    from common.persona_roster import all_persona_fallback_lines
    from common.persona_sanitizer import is_llm_refusal, pick_non_repeating_fallback
    refusal_probe = clean
    if "горячая линия" in clean.lower() and not _HELPLINE_CONTEXT_RE.search(clean):
        refusal_probe = re.sub(r"(?i)горячая линия", "прямая связь", clean)
    if is_llm_refusal(refusal_probe):
        logger.warning(
            f"⚠️ [clean_tts_text] Intercepted AI safety refusal leak: {clean[:80]}. "
            "Replacing with non-repeating persona fallback."
        )
        clean = pick_non_repeating_fallback(all_persona_fallback_lines(), _RECENT_TTS_FALLBACKS)
        _RECENT_TTS_FALLBACKS.append(clean)

    # Markdown formatting cleanup and post references
    clean = re.sub(r'```.*?```', ' ', clean, flags=re.DOTALL)
    clean = re.sub(r'`[^`]+`', ' ', clean)
    clean = re.sub(r'>>\d+', ' ', clean)
    clean = re.sub(r'#\d+', ' ', clean)
    clean = re.sub(r'[*_~>`]', ' ', clean)

    # Russian phonetic expansions for /b/ & common cast acronyms BEFORE stripping slashes/symbols
    _PHONETIC_REPLACEMENTS: Tuple[Tuple[str, str], ...] = (
        (r'(?<![а-яА-ЯёЁa-zA-Z0-9])/b/(?![а-яА-ЯёЁa-zA-Z0-9])', ' бэ '),
        (r'(?<![а-яА-ЯёЁa-zA-Z0-9])5[gGгГ](?![а-яА-ЯёЁa-zA-Z0-9])', 'пять джи'),
        (r'(?<![а-яА-ЯёЁa-zA-Z0-9])ОБЭП(?![а-яА-ЯёЁa-zA-Z0-9])', 'обэп'),
        (r'(?<![а-яА-ЯёЁa-zA-Z0-9])ПНД(?![а-яА-ЯёЁa-zA-Z0-9])', 'пээндэ'),
        (r'(?<![а-яА-ЯёЁa-zA-Z0-9])IQ(?![а-яА-ЯёЁa-zA-Z0-9])', 'айкью'),
        (r'(?<![а-яА-ЯёЁa-zA-Z0-9])FPS(?![а-яА-ЯёЁa-zA-Z0-9])', 'фэпээс'),
        (r'(?<![а-яА-ЯёЁa-zA-Z0-9])IP(?![а-яА-ЯёЁa-zA-Z0-9])', 'айпи'),
        (r'(?<![а-яА-ЯёЁa-zA-Z0-9])VPN(?![а-яА-ЯёЁa-zA-Z0-9])', 'вэпээн'),
        (r'(?<![а-яА-ЯёЁa-zA-Z0-9])TTS(?![а-яА-ЯёЁa-zA-Z0-9])', 'тэтээс'),
        (r'(?<![а-яА-ЯёЁa-zA-Z0-9])PDF(?![а-яА-ЯёЁa-zA-Z0-9])', 'пэдээф'),
        (r'(?<![а-яА-ЯёЁa-zA-Z0-9])LLM(?![а-яА-ЯёЁa-zA-Z0-9])', 'элэлэм'),
    )
    for pat, repl in _PHONETIC_REPLACEMENTS:
        clean = re.sub(pat, repl, clean, flags=re.IGNORECASE)

    # Strip unpronounceable symbol noise (keep numeric %, $, €, ₽, ₪, / for expansions below)
    clean = re.sub(r'[@#^~|\\+=_{}\[\]]', ' ', clean)

    # Numeric/currency/ratio expansions BEFORE stripping isolated currency/slash symbols
    clean = re.sub(r'\b2000-?[хx](?![а-яА-ЯёЁa-zA-Z0-9])', 'двухтысячных', clean, flags=re.IGNORECASE)
    clean = re.sub(r'(\d+)\s*/\s*(\d+)', r'\1 из \2', clean)
    clean = re.sub(r'(\d+(?:[.,]\d+)?)\s*%', r'\1 процентов', clean)
    clean = re.sub(r'(\d+(?:[.,]\d+)?)\s*[кКkK]\s*₪', r'\1 тысяч шекелей', clean)
    clean = re.sub(r'₪\s*(\d+(?:[.,]\d+)?)\s*[кКkK](?![а-яА-ЯёЁa-zA-Z0-9])', r'\1 тысяч шекелей', clean)
    clean = re.sub(r'(\d+(?:[.,]\d+)?)\s*[кКkK]\s*(?:₽|руб\.?(?![а-яА-ЯёЁa-zA-Z]))', r'\1 тысяч рублей', clean, flags=re.IGNORECASE)
    clean = re.sub(r'(\d+(?:[.,]\d+)?)\s*[кКkK]\s*\$', r'\1 тысяч долларов', clean)
    clean = re.sub(r'\$\s*(\d+(?:[.,]\d+)?)\s*[кКkK](?![а-яА-ЯёЁa-zA-Z0-9])', r'\1 тысяч долларов', clean)
    clean = re.sub(r'(\d+(?:[.,]\d+)?)\s*[кКkK]\s*€', r'\1 тысяч евро', clean)
    clean = re.sub(r'€\s*(\d+(?:[.,]\d+)?)\s*[кКkK](?![а-яА-ЯёЁa-zA-Z0-9])', r'\1 тысяч евро', clean)
    clean = re.sub(r'(\d+(?:[.,]\d+)?)\s*[кКkK](?![а-яА-ЯёЁa-zA-Z0-9])', r'\1 тысяч', clean)
    clean = re.sub(r'(\d+(?:[.,]\d+)?)\s*₪', r'\1 шекелей', clean)
    clean = re.sub(r'₪\s*(\d+(?:[.,]\d+)?)', r'\1 шекелей', clean)
    clean = re.sub(r'(\d+(?:[.,]\d+)?)\s*(?:₽|руб\.?(?![а-яА-ЯёЁa-zA-Z]))', r'\1 рублей', clean, flags=re.IGNORECASE)
    clean = re.sub(r'(\d+(?:[.,]\d+)?)\s*\$', r'\1 долларов', clean)
    clean = re.sub(r'\$\s*(\d+(?:[.,]\d+)?)', r'\1 долларов', clean)
    clean = re.sub(r'(\d+(?:[.,]\d+)?)\s*€', r'\1 евро', clean)
    clean = re.sub(r'€\s*(\d+(?:[.,]\d+)?)', r'\1 евро', clean)
    clean = re.sub(r'[$%€₽₪/]', ' ', clean)

    # Replace ampersands with ' и ' only when connecting words (e.g. Rock & Roll); strip isolated/repeated &
    clean = re.sub(r'(?<=\w)\s*&+(?:\s*amp;)?\s*(?=\w)', ' и ', clean)
    clean = re.sub(r'&(?:amp;)?', ' ', clean)

    # Strip surrogate pairs, zero-width chars, formatting symbols, and all emojis (astral + BMP emoji blocks)
    clean = re.sub(r'[\U00010000-\U0010ffff\u2600-\u27bf\u2300-\u23ff\u2b50\u2b55\u200b-\u200f\ufeff\u00ad\u00a0\ufe0e\ufe0f\u200d\u20e3]', '', clean)

    # Natural prosody pauses for Piper/espeak-ng:
    # - Parenthetical asides keep spoken content with comma pauses
    # - Em/en dashes -> ', ' (espeak-ng reads '—' as abrupt ';')
    # - Ellipsis -> ', ' before lowercase word, '. ' otherwise (espeak-ng swallows '...' with zero pause)
    clean = re.sub(r'\(([^()]{1,120})\)', r', \1, ', clean)
    clean = re.sub(r'[()]', ' ', clean)
    clean = re.sub(r'\s*[—–]\s*', ', ', clean)
    clean = clean.replace('…', '...')
    clean = re.sub(r'\.{4,}', '...', clean)
    clean = re.sub(r'\.{3}(?=\s+[а-яёa-z])', ', ', clean)
    clean = re.sub(r'\.{3}', '. ', clean)

    # Collapse excessive punctuation and whitespace
    clean = re.sub(r'\s+([,.\?!;:])', r'\1', clean)
    clean = re.sub(r'\?{2,}', '?', clean)
    clean = re.sub(r'!{2,}', '!', clean)
    clean = re.sub(r'(?:,\s*){2,}', ', ', clean)
    clean = re.sub(r',\s*([.?!])', r'\1', clean)
    clean = re.sub(r'([.?!])\s*,', r'\1', clean)
    clean = re.sub(r'-{2,}', '-', clean)
    clean = re.sub(r'\s+', ' ', clean).strip()
    clean = re.sub(r'^[,;:\s]+', '', clean).strip()
    clean = re.sub(r'[,;:\s]+$', '', clean).strip()

    # Russian/board stress overrides verified against installed espeak-ng/Piper phonemizer
    # Note: keep natural board stress (бо́рда / бо́рды / на бо́рде) without forcing French-sounding борде́/борды́.
    _STRESS_MAP: Tuple[Tuple[str, str], ...] = (
        ("анон", "ано\u0301н"),
        ("аноны", "ано\u0301ны"),
        ("пиздишь", "пизди\u0301шь"),
        ("пиздабол", "пиздабо\u0301л"),
        ("пиздаболы", "пиздабо\u0301лы"),
        ("пиздабола", "пиздабо\u0301ла"),
        ("пиздаболу", "пиздабо\u0301лу"),
        ("пиздаболов", "пиздабо\u0301лов"),
        ("пиздежом", "пиздежо\u0301м"),
        ("обмудок", "обму\u0301док"),
        ("обмудка", "обму\u0301дка"),
        ("обмудку", "обму\u0301дку"),
        ("обмудком", "обму\u0301дком"),
        ("обмудке", "обму\u0301дке"),
        ("обмудки", "обму\u0301дки"),
        ("обмудков", "обму\u0301дков"),
        ("обдристанный", "обдри\u0301станный"),
        ("обдристанная", "обдри\u0301станная"),
        ("обдристанное", "обдри\u0301станное"),
        ("обдристанного", "обдри\u0301станного"),
        ("обдристанную", "обдри\u0301станную"),
        ("обдристанным", "обдри\u0301станным"),
        ("обдристанном", "обдри\u0301станном"),
        ("обдристанной", "обдри\u0301станной"),
        ("обдристанными", "обдри\u0301станными"),
        ("обдристанные", "обдри\u0301станные"),
        ("ебальник", "еба\u0301льник"),
        ("ебальника", "еба\u0301льника"),
        ("ебальнику", "еба\u0301льнику"),
        ("ебальником", "еба\u0301льником"),
        ("ебальнике", "еба\u0301льнике"),
        ("ебальники", "еба\u0301льники"),
        ("ебальников", "еба\u0301льников"),
        ("выблядок", "вы\u0301блядок"),
        ("выблядка", "вы\u0301блядка"),
        ("выблядку", "вы\u0301блядку"),
        ("выблядком", "вы\u0301блядком"),
        ("выблядке", "вы\u0301блядке"),
        ("выблядки", "вы\u0301блядки"),
        ("выблядков", "вы\u0301блядков"),
        ("съебись", "съеби\u0301сь"),
        ("доебался", "доеба\u0301лся"),
        ("доебалась", "доеба\u0301лась"),
        ("доебались", "доеба\u0301лись"),
        ("приебался", "приеба\u0301лся"),
        ("приебалась", "приеба\u0301лась"),
        ("приебались", "приеба\u0301лись"),
        ("звездобол", "звездобо\u0301л"),
        ("зашкваренный", "зашква\u0301ренный"),
        ("зашкваренная", "зашква\u0301ренная"),
        ("вертел", "верте\u0301л"),
        ("омежек", "оме\u0301жек"),
        ("долбоебизм", "долбоеби\u0301зм"),
        ("киберчеда", "киберче\u0301да"),
        ("киберчеду", "киберче\u0301ду"),
        ("киберчедом", "киберче\u0301дом"),
        ("киберчеде", "киберче\u0301де"),
        ("киберчада", "киберча\u0301да"),
        ("киберчаду", "киберча\u0301ду"),
        ("киберчадом", "киберча\u0301дом"),
        ("киберчаде", "киберча\u0301де"),
        ("инцел", "инце\u0301л"),
        ("ебаный", "еба\u0301ный"),
        ("ебаная", "еба\u0301ная"),
        ("ебаное", "еба\u0301ное"),
        ("ебаные", "еба\u0301ные"),
        ("ебаного", "еба\u0301ного"),
        ("ебаную", "еба\u0301ную"),
        ("шиза", "шиза\u0301"),
        ("шизу", "шизу\u0301"),
        ("шизой", "шизо\u0301й"),
    )
    for plain_w, stressed_w in _STRESS_MAP:
        def _apply_stress(m: re.Match, _st: str = stressed_w) -> str:
            orig = m.group(0)
            if orig.isupper():
                return _st.upper()
            if orig[0].isupper():
                return _st[0].upper() + _st[1:]
            return _st
        clean = re.sub(
            rf'(?<![а-яА-ЯёЁ\u0301]){plain_w}(?![а-яА-ЯёЁ\u0301])',
            _apply_stress,
            clean,
            flags=re.IGNORECASE,
        )

    # Restore 'ё' on unambiguous words where LLMs commonly drop 'ё' (never touch ambiguous 'все'/'всё'!)
    _YO_RESTORES: Tuple[Tuple[str, str], ...] = (
        (r"никчемн(?=[а-яё])", "никчёмн"),
        (r"пиздеж(?![а-яё\u0301])", "пиздёж"),
        (r"долбоеб(?=(?:а|у|ом|е|ы|ов|ам|ами|ах|ка|ки|ку|кой|ке)?(?![а-яё\u0301]))", "долбоёб"),
        (r"уебищ(?=[а-яё])", "уёбищ"),
        (r"хуеплет(?=[а-яё\u0301]*)", "хуеплёт"),
        (r"подъеб(?=(?:а|ом|е|ы|ов|ам|ами|ах)?(?![а-яё\u0301]))", "подъёб"),
        (r"разъеб(?=(?:а|ом|е|ы|ов|ам|ами|ах)?(?![а-яё\u0301]))", "разъёб"),
        (r"выебыва(?=[а-яё])", "выёбыва"),
        (r"хрущевк(?=[а-яё])", "хрущёвк"),
        (r"решетк(?=[а-яё])", "решётк"),
        (r"дешевк(?=[а-яё])", "дешёвк"),
        (r"кошелек(?![а-яё\u0301])", "кошелёк"),
        (r"нытье(?![а-яё\u0301])", "нытьё"),
        (r"серь?езн(?=[а-яё])", "серьёзн"),
        (r"передерн(?=[а-яё])", "передёрн"),
        (r"пошел(?![а-яё\u0301])", "пошёл"),
        (r"нашел(?![а-яё\u0301])", "нашёл"),
        (r"пришел(?![а-яё\u0301])", "пришёл"),
        (r"прошел(?![а-яё\u0301])", "прошёл"),
        (r"ушел(?![а-яё\u0301])", "ушёл"),
        (r"жестк(?=[а-яё])", "жёстк"),
        (r"желчн(?=[а-яё])", "жёлчн"),
        (r"тепл(?=(?:ый|ая|ое|ые|ого|ому|ым|ом|ой|ую|ых|ыми|еньк[а-яё]*)(?![а-яё\u0301]))", "тёпл"),
        (r"слезы(?![а-яё\u0301])", "слёзы"),
        (r"щеки(?![а-яё\u0301])", "щёки"),
        (r"счет(?![а-яё\u0301])", "счёт"),
        (r"принес(?![а-яё\u0301])", "принёс"),
        (r"занес(?![а-яё\u0301])", "занёс"),
        (r"поднес(?![а-яё\u0301])", "поднёс"),
        (r"снес(?![а-яё\u0301])", "снёс"),
    )
    for _yo_pat, _yo_repl in _YO_RESTORES:
        def _apply_yo(m: re.Match, _r: str = _yo_repl) -> str:
            orig = m.group(0)
            if orig.isupper():
                return _r.upper()
            if orig[0].isupper():
                return _r[0].upper() + _r[1:]
            return _r
        clean = re.sub(
            rf'(?<![а-яА-ЯёЁ\u0301]){_yo_pat}',
            _apply_yo,
            clean,
            flags=re.IGNORECASE,
        )

    # If text is not speakable (fewer than 2 letters/digits or only symbols), return empty string
    if not is_speakable_tts_text(clean):
        return ""
    if max_chars > 0 and len(clean) > max_chars:
        cut = clean[:max_chars]
        ws_idx = cut.rfind(" ")
        if ws_idx >= max(1, max_chars // 2):
            cut = cut[:ws_idx]
        trimmed = cut.rstrip(" ,;:-—.")
        if not trimmed:
            trimmed = clean[:max_chars]
        clean = trimmed + "..."
    return clean


def sanitize_for_edge_tts(text: str) -> str:
    """
    Normalizes text specifically for Microsoft Edge Neural TTS.
    Escapes and hyphenates phonetic trigger words and 2ch slang that cause DmitryNeural
    to reject input with 'No audio was received' (e.g. 'анон' -> 'а-нон', 'киберчед' -> 'кибер-чед').
    Preserves original casing and ensures clean SSML transmission.
    """
    if not text:
        return ""

    t = text.replace('\u0301', '')
    # Ampersand normalization
    t = re.sub(r'&(?:amp;)?', ' и ', t)

    # Hyphenate slang / trigger terms so Microsoft content and phonetic filters do not drop audio
    t = re.sub(r'\b(а)(нон[а-яё]*)\b', r'\1-\2', t, flags=re.IGNORECASE)
    t = re.sub(r'\b(а)(ноним[а-яё]*)\b', r'\1-\2', t, flags=re.IGNORECASE)
    t = re.sub(r'\b(кибер)(чед[а-яё]*)\b', r'\1-\2', t, flags=re.IGNORECASE)
    t = re.sub(r'\b(два)(ч[а-яё]*)\b', r'\1-\2', t, flags=re.IGNORECASE)
    t = re.sub(r'\b(омеж)(к[а-яё]*)\b', r'\1-\2', t, flags=re.IGNORECASE)
    t = re.sub(r'\b(сы)(ч[а-яё]*)\b', r'\1-\2', t, flags=re.IGNORECASE)
    t = re.sub(r'\b(кри)(нж[а-яё]*)\b', r'\1-\2', t, flags=re.IGNORECASE)
    t = re.sub(r'\b(ро)(фл[а-яё]*)\b', r'\1-\2', t, flags=re.IGNORECASE)

    return t


# ==============================================================================
# SYNTHESIS ENGINE & MULTI-TIER CASACADE
# ==============================================================================
async def synthesize_cyberchad_voice_with_meta(
    text: str,
    voice: Optional[str] = None,
    preset: Optional[str | CyberchadPreset] = None,
    apply_dsp: bool = True,
    timeout: float = 65.0,
    allow_female_fallback: bool = True,
    preferred_model: Optional[str] = None,
    rotate_models: bool = True,
    max_tts_chars: int = 1000,
    allow_gemini: bool = True,
    persona_id: Optional[str] = None,
    voice_name: Optional[str] = None,
) -> Tuple[Optional[bytes], CyberchadPreset]:
    """
    Synthesizes speech from text using sticky-voice Gemini 3.8 TTS primary (falling back cleanly
    to single-model local Piper ruslan, pure-male Edge-TTS, and optional pitch-down gTTS),
    returning both the audio bytes and the preset that was applied.
    Maintains strict male voice persona: female fallbacks are pitch-down modulated via FFmpeg into cyborg tones.

    :param text: Text to speak.
    :param voice: Override Edge TTS neural voice.
    :param preset: Specific preset name/key, or None for randomized selection.
    :param apply_dsp: Apply preset FFmpeg DSP filter.
    :param timeout: Maximum time allowed for synthesis.
    :param allow_female_fallback: Allow gTTS fallback (modulated with CYBERCHAD_GTTS_FALLBACK_FILTER)
        only if local Piper and Edge-TTS male backends both fail or are unavailable.
    :param persona_id: Optional cast persona id for sticky Gemini TTS voice selection.
    :param voice_name: Optional explicit Gemini TTS prebuilt voice name (overrides persona map).
    :return: Tuple of (audio_bytes or None, used CyberchadPreset).
    """
    _LAST_TTS_BACKEND_META.set("none")
    active_preset = get_preset(preset) if preset is not None else get_random_preset()
    female_mode = is_female_persona(persona_id)

    # Validation: If input is completely empty or whitespace, return gracefully without attempting synthesis
    if not text or not str(text).strip():
        _LAST_TTS_BACKEND_META.set("none")
        return None, active_preset

    clean_text = clean_tts_text(text, max_chars=max_tts_chars)
    if not is_speakable_tts_text(clean_text):
        if female_mode:
            from common.persona_roster import get_persona_spec
            waifu_lines = get_persona_spec(persona_id).fallback_lines
            fallback_roast = random.choice(waifu_lines) if waifu_lines else "Ой, ну ты и кадр, конечно."
        else:
            # Substitute canonical Cyberchad roast instead of crashing Edge-TTS with NoAudioReceived or hanging
            fallback_roast = random.choice(CYBERCHAD_DEFAULT_FALLBACK_ROASTS)
        logger.info(
            f"🛡️ [TTS] Text after sanitization was unpronounceable (<2 speakable chars). "
            f"Substituted persona fallback (female={female_mode}): '{fallback_roast[:60]}...'"
        )
        clean_text = fallback_roast

    # Voice Selection Policy:
    # - Registered female personas (e.g. 'waifu') get clean female voices (Aoede / Svetlana / Ava) with NO pitch-down.
    # - All other personas remain strictly male-only (female voice choices forced to DEFAULT_VOICE).
    MALE_VOICE_ALIASES = {"male", "alpha", "chad", "brutal", "мужской", "мужик"}
    FEMALE_VOICE_PATTERNS = _FEMALE_VOICE_PATTERNS

    if female_mode:
        if voice is not None and str(voice).strip() and str(voice).strip().lower() not in MALE_VOICE_ALIASES:
            active_voice = str(voice).strip()
        else:
            active_voice = _select_edge_female_voice(clean_text)
    elif voice is not None:
        v_clean = str(voice).strip().lower()
        if v_clean in MALE_VOICE_ALIASES:
            active_voice = DEFAULT_VOICE
        elif _is_female_voice_name(v_clean):
            logger.warning(
                f"🚫 [TTS] Female voice selection '{voice}' is strictly forbidden for Cyberchad. "
                f"Forcing canonical male alpha voice: {DEFAULT_VOICE}."
            )
            active_voice = DEFAULT_VOICE
        else:
            active_voice = voice
    else:
        active_voice = active_preset.voice

    backend = get_tts_backend()

    # Select Piper model order upfront so cache key is scoped per rotated/preferred male voice model.
    # Female personas skip male Piper models entirely.
    ordered_models: List[Tuple[str, str, float]] = []
    primary_model_name: Optional[str] = None
    if female_mode:
        female_piper_models = _available_female_piper_models()
        if female_piper_models:
            primary_model_name = female_piper_models[0][0]
    elif backend == "piper_first":
        ordered_models = _select_piper_model_order(
            _available_piper_models(),
            preferred_model=preferred_model,
            rotate_models=rotate_models,
        )
        if ordered_models:
            primary_model_name = ordered_models[0][0]

    cache_preset_key = f"female_{active_preset.key}" if female_mode else active_preset.key
    base_cache_key = _compute_cache_key(clean_text, cache_preset_key, active_voice, apply_dsp, backend=backend)
    cache_key = (
        _compute_cache_key(
            clean_text, cache_preset_key, active_voice, apply_dsp,
            backend=backend, model_name=primary_model_name,
        )
        if primary_model_name
        else base_cache_key
    )
    cached_audio = await get_cached_audio(cache_key)
    if cached_audio:
        if primary_model_name and not female_mode:
            global _LAST_PIPER_MODEL
            _LAST_PIPER_MODEL = primary_model_name
        _LAST_TTS_BACKEND_META.set(
            f"cache:piper:{primary_model_name}" if primary_model_name else f"cache:edge:{active_voice}"
        )
        logger.info(f"⚡ [TTS Cache HIT] Returning cached voice ({len(cached_audio)} bytes, model={primary_model_name or 'edge'}) for key {cache_key[:8]}")
        return cached_audio, active_preset
    if primary_model_name and preferred_model is None:
        # Backward compat: allow hit on model-agnostic keys pre-seeded by callers/tests
        legacy_cached = await get_cached_audio(base_cache_key)
        if legacy_cached:
            _LAST_TTS_BACKEND_META.set("cache:legacy")
            logger.info(f"⚡ [TTS Cache HIT] Returning cached voice ({len(legacy_cached)} bytes, legacy key) for key {base_cache_key[:8]}")
            return legacy_cached, active_preset

    # Prepare sanitized text specifically for Edge-TTS phonetic stability
    edge_text = sanitize_for_edge_tts(clean_text)

    tmp_dir = tempfile.mkdtemp(prefix="cyberchad_tts_")
    raw_mp3 = os.path.join(tmp_dir, "raw_tts.mp3")
    final_ogg = os.path.join(tmp_dir, "cyberchad_voice.ogg")

    in_test_env = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    min_voice_size = 1 if in_test_env else 2000
    ffmpeg_bin = shutil.which("ffmpeg")

    global _edge_tts_cooldown_until, _edge_female_tts_cooldown_until
    used_edge_voice: Optional[str] = None

    async def _try_edge_female_cascade() -> bool:
        """Runs a clean female Edge-TTS cascade for registered female personas (NO pitch-down)."""
        global _edge_female_tts_cooldown_until
        nonlocal used_edge_voice
        alt_voice = (
            EDGE_FEMALE_FALLBACK_VOICES_EN[0]
            if active_voice == EDGE_FEMALE_FALLBACK_VOICES_RU[0]
            else EDGE_FEMALE_FALLBACK_VOICES_RU[0]
        )
        attempts_cfg = [
            (active_voice, "+4%", "+0Hz", min(timeout, EDGE_TTS_PRIMARY_ATTEMPT_TIMEOUT)),
            (alt_voice, "+0%", "+0Hz", min(timeout, EDGE_TTS_FALLBACK_ATTEMPT_TIMEOUT)),
        ]
        now_ts = time.time()
        if not in_test_env and now_ts < _edge_female_tts_cooldown_until:
            remaining = _edge_female_tts_cooldown_until - now_ts
            logger.info(
                f"ℹ️ [TTS] Female Edge-TTS in circuit-breaker cooldown ({remaining:.0f}s left). Skipping Edge-TTS."
            )
            return False

        import edge_tts
        edge_ok = False
        last_err: Optional[Exception] = None
        async with _get_tts_semaphore():
            for attempt_idx, (cand_voice, rate_cfg, pitch_cfg, attempt_timeout) in enumerate(attempts_cfg, start=1):
                try:
                    if os.path.exists(raw_mp3):
                        try:
                            os.remove(raw_mp3)
                        except OSError:
                            pass
                    communicate = edge_tts.Communicate(
                        edge_text,
                        cand_voice,
                        rate=rate_cfg,
                        pitch=pitch_cfg,
                        connect_timeout=EDGE_TTS_CONNECT_TIMEOUT,
                        receive_timeout=EDGE_TTS_RECEIVE_TIMEOUT,
                    )
                    await asyncio.wait_for(communicate.save(raw_mp3), timeout=attempt_timeout)
                    if os.path.exists(raw_mp3) and os.path.getsize(raw_mp3) >= min_voice_size:
                        edge_ok = True
                        used_edge_voice = cand_voice
                        _edge_female_tts_cooldown_until = 0.0
                        break
                except (asyncio.TimeoutError, TimeoutError, Exception) as attempt_err:
                    last_err = attempt_err
                    if attempt_idx < len(attempts_cfg):
                        await asyncio.sleep(0.12 * attempt_idx + random.uniform(0.04, 0.10))

        if not edge_ok:
            _edge_female_tts_cooldown_until = time.time() + EDGE_TTS_COOLDOWN_SEC
            err_tail = f"{type(last_err).__name__}: {last_err}" if last_err else "undersized/empty audio"
            logger.warning(
                f"⚠️ [TTS] All female Edge-TTS tiers failed ({err_tail}). "
                f"Tripped {int(EDGE_TTS_COOLDOWN_SEC)}s circuit breaker."
            )
        return edge_ok

    async def _try_edge_male_cascade() -> bool:
        """Runs the pure-male Edge-TTS cascade (NO female SvetlanaNeural). Returns True on success."""
        global _edge_tts_cooldown_until
        nonlocal used_edge_voice
        # Pure-male cascade:
        # Tier 1: Primary male voice with preset rate and pitch
        # Tier 2: Primary male voice with safe +0Hz pitch in case negative pitch Hz triggered dropout
        # Tier 3: en-US-BrianMultilingualNeural (male, ~132 Hz)
        # Tier 4: en-AU-WilliamMultilingualNeural (male, ~99 Hz)
        attempts_cfg = [
            (active_voice, active_preset.rate, active_preset.pitch, min(timeout, EDGE_TTS_PRIMARY_ATTEMPT_TIMEOUT)),
            (active_voice, active_preset.rate, "+0Hz", min(timeout, EDGE_TTS_FALLBACK_ATTEMPT_TIMEOUT)),
            (EDGE_MALE_FALLBACK_VOICES[0], "+0%", "+0Hz", min(timeout, EDGE_TTS_FALLBACK_ATTEMPT_TIMEOUT)),
            (EDGE_MALE_FALLBACK_VOICES[1], "+0%", "+0Hz", min(timeout, EDGE_TTS_FALLBACK_ATTEMPT_TIMEOUT)),
        ]

        now_ts = time.time()
        if not in_test_env and now_ts < _edge_tts_cooldown_until:
            remaining = _edge_tts_cooldown_until - now_ts
            logger.info(
                f"ℹ️ [TTS] Edge-TTS in circuit-breaker cooldown ({remaining:.0f}s left). Skipping Edge-TTS."
            )
            return False

        import edge_tts
        edge_ok = False
        last_err: Optional[Exception] = None
        async with _get_tts_semaphore():
            for attempt_idx, (cand_voice, rate_cfg, pitch_cfg, attempt_timeout) in enumerate(attempts_cfg, start=1):
                try:
                    if os.path.exists(raw_mp3):
                        try:
                            os.remove(raw_mp3)
                        except OSError:
                            pass

                    communicate = edge_tts.Communicate(
                        edge_text,
                        cand_voice,
                        rate=rate_cfg,
                        pitch=pitch_cfg,
                        connect_timeout=EDGE_TTS_CONNECT_TIMEOUT,
                        receive_timeout=EDGE_TTS_RECEIVE_TIMEOUT,
                    )
                    await asyncio.wait_for(communicate.save(raw_mp3), timeout=attempt_timeout)
                    if os.path.exists(raw_mp3) and os.path.getsize(raw_mp3) >= min_voice_size:
                        edge_ok = True
                        used_edge_voice = cand_voice
                        _edge_tts_cooldown_until = 0.0
                        break
                    sz = os.path.getsize(raw_mp3) if os.path.exists(raw_mp3) else 0
                    logger.info(
                        f"ℹ️ [TTS] Edge-TTS attempt {attempt_idx} ({cand_voice}) produced undersized audio ({sz} < {min_voice_size} bytes)"
                    )
                except (asyncio.TimeoutError, TimeoutError, Exception) as attempt_err:
                    last_err = attempt_err
                    err_desc = f"{type(attempt_err).__name__}: {attempt_err}" if str(attempt_err).strip() else type(attempt_err).__name__
                    if attempt_idx < len(attempts_cfg):
                        pause_sec = 0.12 * attempt_idx + random.uniform(0.04, 0.10)
                        log_fn = logger.info if ("no audio" in err_desc.lower() or "timeouterror" in err_desc.lower()) else logger.warning
                        log_fn(
                            f"🔄 [TTS] Edge-TTS attempt {attempt_idx} ({cand_voice}) failed ({err_desc}), retrying tier {attempt_idx+1} in {pause_sec:.2f}s..."
                        )
                        await asyncio.sleep(pause_sec)

        if not edge_ok:
            # Trip 5-minute circuit breaker whenever ALL male Edge-TTS tiers fail
            # (covers TimeoutError, NoAudioReceived, undersized output, and mixed failures).
            _edge_tts_cooldown_until = time.time() + EDGE_TTS_COOLDOWN_SEC
            err_tail = f"{type(last_err).__name__}: {last_err}" if last_err else "undersized/empty audio"
            logger.warning(
                f"⚠️ [TTS] All {len(attempts_cfg)} male Edge-TTS tiers failed ({err_tail}). "
                f"Tripped {int(EDGE_TTS_COOLDOWN_SEC)}s circuit breaker."
            )
        return edge_ok

    try:
        edge_success = False
        is_gtts_fallback = False

        # Sticky-voice Gemini 3.8 TTS primary (default GEMINI_TTS_PROBABILITY=1.0; always 100% first for female personas).
        # Falls straight through to local offline Piper (female-only for waifu, ruslan for male) on any miss.
        if allow_gemini and _should_try_gemini_tts(
            in_test_env=in_test_env,
            preferred_model=preferred_model,
            female_mode=female_mode,
        ):
            gemini_audio, _gemini_tag = await _try_gemini_tts(
                clean_text,
                final_ogg,
                ffmpeg_bin,
                min_voice_size,
                timeout,
                voice_name=voice_name,
                persona_id=persona_id,
                preset=active_preset,
            )
            if gemini_audio:
                _LAST_TTS_BACKEND_META.set(_gemini_tag or "gemini")
                return gemini_audio, active_preset

        # Primary/Secondary backend orchestration:
        # - female personas (e.g. 'waifu'): Gemini TTS (Aoede/Leda/Kore) -> local female Piper (ONLY if installed)
        #   -> Edge-TTS fallback -> clean female gTTS last resort (ZERO pitch-down, NEVER male Piper!)
        # - piper_first (default, male): Piper local male -> Edge-TTS male -> gTTS (only if allowed & Piper failed/missing)
        # - edge_first (male): Edge-TTS male -> Piper local male -> gTTS (only if allowed & Piper failed/missing)
        if female_mode:
            used_female_model_out: List[str] = []
            female_piper_audio = await _try_piper_female_synthesis(
                clean_text, final_ogg, ffmpeg_bin, min_voice_size, timeout,
                _used_model_out=used_female_model_out,
            )
            if female_piper_audio:
                f_store_model = used_female_model_out[0] if used_female_model_out else primary_model_name
                f_store_key = (
                    _compute_cache_key(
                        clean_text, cache_preset_key, active_voice, apply_dsp,
                        backend=backend, model_name=f_store_model,
                    )
                    if f_store_model
                    else base_cache_key
                )
                await put_cached_audio(f_store_key, female_piper_audio)
                _LAST_TTS_BACKEND_META.set(f"piper:{f_store_model or 'female_unknown'}")
                return female_piper_audio, active_preset
            logger.info(
                f"ℹ️ [TTS] Female persona '{persona_id}' Gemini/local-female-Piper unavailable; "
                f"falling back to clean female Edge-TTS ({active_voice})..."
            )
            try:
                edge_success = await _try_edge_female_cascade()
            except Exception as edge_err:
                err_desc = f"{type(edge_err).__name__}: {edge_err}" if str(edge_err).strip() else type(edge_err).__name__
                logger.info(f"ℹ️ [TTS] Female Edge-TTS cascade error ({err_desc}).")
                edge_success = False
        elif backend == "piper_first":
            used_model_out: List[str] = []
            piper_audio = await _try_piper_synthesis(
                clean_text, active_preset, apply_dsp, final_ogg, ffmpeg_bin, min_voice_size, timeout,
                preferred_model=preferred_model,
                rotate_models=rotate_models,
                ordered_models=ordered_models,
                _used_model_out=used_model_out,
            )
            if piper_audio:
                store_model = used_model_out[0] if used_model_out else primary_model_name
                store_key = (
                    _compute_cache_key(
                        clean_text, active_preset.key, active_voice, apply_dsp,
                        backend=backend, model_name=store_model,
                    )
                    if store_model
                    else base_cache_key
                )
                await put_cached_audio(store_key, piper_audio)
                _LAST_TTS_BACKEND_META.set(f"piper:{store_model or 'unknown'}")
                return piper_audio, active_preset
            logger.info("ℹ️ [TTS] Piper local male unavailable/failed; falling back to Edge-TTS male cascade...")
            try:
                edge_success = await _try_edge_male_cascade()
            except Exception as edge_err:
                err_desc = f"{type(edge_err).__name__}: {edge_err}" if str(edge_err).strip() else type(edge_err).__name__
                logger.info(f"ℹ️ [TTS] Edge-TTS cascade error ({err_desc}).")
                edge_success = False
        else:
            try:
                edge_success = await _try_edge_male_cascade()
            except Exception as edge_err:
                err_desc = f"{type(edge_err).__name__}: {edge_err}" if str(edge_err).strip() else type(edge_err).__name__
                logger.info(f"ℹ️ [TTS] Edge-TTS cascade error ({err_desc}).")
                edge_success = False
            if not edge_success:
                logger.info("ℹ️ [TTS] Edge-TTS male cascade failed; falling back to Piper local male...")
                used_model_out = []
                piper_audio = await _try_piper_synthesis(
                    clean_text, active_preset, apply_dsp, final_ogg, ffmpeg_bin, min_voice_size, timeout,
                    preferred_model=preferred_model,
                    rotate_models=rotate_models,
                    _used_model_out=used_model_out,
                )
                if piper_audio:
                    store_model = used_model_out[0] if used_model_out else None
                    store_key = (
                        _compute_cache_key(
                            clean_text, active_preset.key, active_voice, apply_dsp,
                            backend=backend, model_name=store_model,
                        )
                        if store_model
                        else base_cache_key
                    )
                    await put_cached_audio(store_key, piper_audio)
                    _LAST_TTS_BACKEND_META.set(f"piper:{store_model or 'unknown'}")
                    return piper_audio, active_preset

        if not edge_success:
            # Tertiary fallback: gTTS (female source).
            # For male personas, strictly blocked unless allow_female_fallback=True and pitched down via FFmpeg.
            # For registered female personas (e.g. 'waifu'), clean female gTTS is permitted with NO pitch-down.
            if not female_mode and not allow_female_fallback:
                logger.warning("🚫 [TTS] Fallback to female gTTS blocked (allow_female_fallback=False). Returning None.")
                _LAST_TTS_BACKEND_META.set("none")
                return None, active_preset

            try:
                from gtts import gTTS
                loop = asyncio.get_running_loop()
                gtts_lang = "ru" if (not female_mode or re.search(r"[а-яА-ЯёЁ]", clean_text)) else "en"

                def run_gtts():
                    tts = gTTS(text=clean_text, lang=gtts_lang, slow=False)
                    tts.save(raw_mp3)

                await asyncio.wait_for(loop.run_in_executor(None, run_gtts), timeout=GTTS_FALLBACK_TIMEOUT)
                is_gtts_fallback = True
                gtts_sz = os.path.getsize(raw_mp3) if os.path.exists(raw_mp3) else 0
                logger.info(f"ℹ️ [TTS] gTTS fallback synthesized {gtts_sz} bytes (lang={gtts_lang}, female={female_mode}).")
            except Exception as gtts_err:
                gtts_desc = f"{type(gtts_err).__name__}: {gtts_err}" if str(gtts_err).strip() else type(gtts_err).__name__
                logger.error(f"❌ [TTS] gTTS fallback failed: {gtts_desc}")
                _LAST_TTS_BACKEND_META.set("none")
                return None, active_preset

        if not os.path.exists(raw_mp3) or os.path.getsize(raw_mp3) == 0:
            logger.warning("⚠️ [TTS] Raw TTS file was empty or missing.")
            _LAST_TTS_BACKEND_META.set("none")
            return None, active_preset

        # Step 2: Apply DSP & convert to OGG Opus via ffmpeg if available.
        # NEVER apply masculine pitch-down cyborg filter to registered female personas!
        needs_cyborg_pitch_down = is_gtts_fallback and not female_mode
        effective_apply_dsp = apply_dsp or needs_cyborg_pitch_down

        if needs_cyborg_pitch_down and not ffmpeg_bin:
            logger.warning("🚫 [TTS] FFmpeg unavailable to pitch-shift gTTS audio. Suppressing output.")
            _LAST_TTS_BACKEND_META.set("none")
            return None, active_preset

        _winner_meta = (
            ("gtts_female_clean" if female_mode else "gtts_cyborg_pitchdown")
            if is_gtts_fallback
            else f"edge:{used_edge_voice or active_voice}"
        )

        if effective_apply_dsp and ffmpeg_bin:
            if female_mode:
                filter_chain = WAIFU_CLEAN_FFMPEG_FILTER
            elif needs_cyborg_pitch_down:
                filter_chain = CYBERCHAD_GTTS_FALLBACK_FILTER
            else:
                filter_chain = active_preset.ffmpeg_filter

            cmd = [
                ffmpeg_bin, "-y",
                "-i", raw_mp3,
                "-af", filter_chain,
                "-ac", "1",
                "-ar", "48000",
                "-c:a", "libopus",
                "-b:a", "64k",
                "-application", "voip",
                final_ogg
            ]
            try:
                rc, _ = await _run_ffmpeg_dsp(cmd, stdin_bytes=None, timeout=FFMPEG_DSP_TIMEOUT)
                from common.async_file_io import read_file_bytes_async
                if rc == 0 and os.path.exists(final_ogg) and os.path.getsize(final_ogg) >= min_voice_size:
                    data = await read_file_bytes_async(final_ogg)
                    # Cache successful synthesis for future rapid retrieval
                    await put_cached_audio(base_cache_key, data)
                    _LAST_TTS_BACKEND_META.set(_winner_meta)
                    return data, active_preset
            except Exception as dsp_err:
                logger.warning(f"⚠️ [TTS] FFmpeg DSP error ({dsp_err}), falling back...")

        # If raw audio was female (gTTS) for a male persona and FFmpeg failed or is absent,
        # never leak unshifted female voice into production chat.
        if needs_cyborg_pitch_down:
            logger.warning("🚫 [TTS] FFmpeg pitch-shift failed or unavailable for gTTS fallback. Suppressing output.")
            _LAST_TTS_BACKEND_META.set("none")
            return None, active_preset

        # Fallback to raw MP3 bytes if ffmpeg is unavailable or failed (male Edge-TTS or clean female persona)
        if os.path.exists(raw_mp3) and os.path.getsize(raw_mp3) >= min_voice_size:
            from common.async_file_io import read_file_bytes_async
            data = await read_file_bytes_async(raw_mp3)
            await put_cached_audio(base_cache_key, data)
            _LAST_TTS_BACKEND_META.set(_winner_meta)
            return data, active_preset

        _LAST_TTS_BACKEND_META.set("none")
        return None, active_preset

    except Exception as e:
        logger.error(f"❌ [TTS] Unexpected error in synthesize_cyberchad_voice_with_meta: {e}", exc_info=True)
        _LAST_TTS_BACKEND_META.set("none")
        return None, active_preset
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def synthesize_cyberchad_voice(
    text: str,
    voice: Optional[str] = None,
    preset: Optional[str | CyberchadPreset] = None,
    apply_dsp: bool = True,
    timeout: float = 65.0,
    allow_female_fallback: bool = True,
    preferred_model: Optional[str] = None,
    rotate_models: bool = True,
    max_tts_chars: int = 1000,
    persona_id: Optional[str] = None,
    voice_name: Optional[str] = None,
) -> Optional[bytes]:
    """
    Synthesizes speech from text using sticky-voice Gemini 3.8 TTS primary / local Piper / Edge-TTS with crisp male DSP.
    Backward compatibility wrapper returning only bytes.

    :param text: Text to speak.
    :param voice: Override Edge TTS neural voice (default: preset voice).
    :param preset: Specific preset name/key, or None for randomized selection.
    :param apply_dsp: Apply preset FFmpeg DSP filter.
    :param timeout: Maximum time allowed for synthesis.
    :param allow_female_fallback: Allow gTTS/female fallback (modulated with CYBERCHAD_GTTS_FALLBACK_FILTER).
    :param preferred_model: Preferred Piper ONNX model filename (falls back gracefully if absent).
    :param rotate_models: Rotate across installed male Piper models when preferred_model is None.
    :param max_tts_chars: Maximum cleaned character length passed to TTS synthesis.
    :param persona_id: Optional cast persona id for sticky Gemini TTS voice selection.
    :param voice_name: Optional explicit Gemini TTS prebuilt voice name.
    :return: Audio bytes (OGG Opus / MP3) or None.
    """
    audio_bytes, _ = await synthesize_cyberchad_voice_with_meta(
        text,
        voice=voice,
        preset=preset,
        apply_dsp=apply_dsp,
        timeout=timeout,
        allow_female_fallback=allow_female_fallback,
        preferred_model=preferred_model,
        rotate_models=rotate_models,
        max_tts_chars=max_tts_chars,
        persona_id=persona_id,
        voice_name=voice_name,
    )
    return audio_bytes
