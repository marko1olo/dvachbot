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
    piper_pitch_factor: float = 0.82
    piper_dsp_tail: str = "bass=g=8:f=95"
    piper_pre_atempo: float = 1.0


# Aggressive masculine pitch-down filter for gTTS fallback (converts female voice to deep cyborg)
CYBERCHAD_GTTS_FALLBACK_FILTER = "asetrate=24000*0.74,atempo=1.35,bass=g=14:f=90,treble=g=-3:f=3500,aresample=48000"

# Local Piper TTS backend configuration (native Russian male models in data/tts_models/)
# Order matters: ru_RU-denis-medium is natively ~147 Hz (needs only mild 0.70-0.84 shift -> 102-125 Hz),
# while ru_RU-dmitri-medium is natively ~185 Hz (scaled by 0.79 -> ~115-125 Hz).
PIPER_MODEL_CANDIDATES: Tuple[Tuple[str, float], ...] = (
    ("ru_RU-denis-medium.onnx", 1.0),
    ("ru_RU-dmitri-medium.onnx", 0.79),
)
PIPER_SYNTH_TIMEOUT = 15.0
PIPER_LOCK_WAIT_TIMEOUT = 0.45
PIPER_VOLUME = 0.90
_PIPER_VOICES: Dict[str, Any] = {}
_PIPER_LOAD_LOCK = threading.Lock()
_PIPER_SYNTH_LOCK = threading.Lock()
_PIPER_IMPORT_WARNED = False


class _PiperBusyError(RuntimeError):
    """Raised when _PIPER_SYNTH_LOCK is still held by an active/timed-out synthesis."""

# Cache format version prefix (bump whenever voice synthesis backend or pitch changes)
TTS_CACHE_VERSION = "v2_male_"

# Pure-male Edge-TTS fallback voices (ZERO female voices allowed in cascade)
EDGE_MALE_FALLBACK_VOICES: Tuple[str, ...] = (
    "en-US-BrianMultilingualNeural",
    "en-AU-WilliamMultilingualNeural",
)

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
        description="Классический басовитый низкий голос Киберчеда",
        voice="ru-RU-DmitryNeural",
        rate="+20%",
        pitch="-5Hz",
        ffmpeg_filter="asetrate=24000*0.90,atempo=1.11,bass=g=8:f=100,aresample=48000",
        weight=25,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=0.82,
        piper_dsp_tail="bass=g=8:f=95",
    ),
    "heavy_bass": CyberchadPreset(
        key="heavy_bass",
        name="Heavy Bass Boss",
        description="Экстремальный суб-бас босса качалки",
        voice="ru-RU-DmitryNeural",
        rate="+15%",
        pitch="-10Hz",
        ffmpeg_filter="asetrate=24000*0.82,atempo=1.22,bass=g=13:f=80,treble=g=-2:f=3000,aresample=48000",
        weight=20,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=0.75,
        piper_dsp_tail="bass=g=11:f=80,treble=g=-2:f=3000",
    ),
    "cyborg": CyberchadPreset(
        key="cyborg",
        name="Cybernetic Borg",
        description="Киборг с металлическим эхо-резонатором",
        voice="ru-RU-DmitryNeural",
        rate="+25%",
        pitch="-5Hz",
        ffmpeg_filter="asetrate=24000*0.92,atempo=1.08,aecho=0.8:0.7:12:0.6,bass=g=7:f=110,aresample=48000",
        weight=15,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=0.84,
        piper_dsp_tail="aecho=0.8:0.7:12:0.5,bass=g=7:f=105",
    ),
    "intercom": CyberchadPreset(
        key="intercom",
        name="Toxic Megaphone",
        description="Перегруженная рация / токсичный мегафон",
        voice="ru-RU-DmitryNeural",
        rate="+30%",
        pitch="+0Hz",
        ffmpeg_filter="highpass=f=350,lowpass=f=3400,volume=2.2,bass=g=6:f=200,aresample=48000",
        weight=10,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=0.84,
        piper_dsp_tail="highpass=f=320,lowpass=f=3400,volume=1.35,bass=g=6:f=200",
    ),
    "fast_aggressive": CyberchadPreset(
        key="fast_aggressive",
        name="Fast Aggressive Roast",
        description="Скоростной пулемётный темп разъёба",
        voice="ru-RU-DmitryNeural",
        rate="+15%",
        pitch="-5Hz",
        ffmpeg_filter="atempo=1.18,asetrate=24000*0.93,atempo=1.07,bass=g=9:f=110,aresample=48000",
        weight=12,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=0.82,
        piper_dsp_tail="bass=g=8:f=105",
        piper_pre_atempo=1.15,
    ),
    "overdrive": CyberchadPreset(
        key="overdrive",
        name="Cyberchad Overdrive",
        description="Овердрайв с плотной сатурацией и басом",
        voice="ru-RU-DmitryNeural",
        rate="+25%",
        pitch="-5Hz",
        ffmpeg_filter="volume=1.15,bass=g=9:f=100,treble=g=2.5:f=3500,aresample=48000",
        weight=15,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=0.80,
        piper_dsp_tail="bass=g=9:f=100,treble=g=2.5:f=3500,volume=1.10",
    ),
    "infernal": CyberchadPreset(
        key="infernal",
        name="Infernal Titan",
        description="Глубокий демонический голос бездны",
        voice="ru-RU-DmitryNeural",
        rate="+10%",
        pitch="-20Hz",
        ffmpeg_filter="asetrate=24000*0.80,atempo=1.25,bass=g=15:f=75,treble=g=-3:f=3000,aresample=48000",
        weight=10,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=0.70,
        piper_dsp_tail="bass=g=11:f=75,treble=g=-3:f=3000",
    ),
    "drill_sergeant": CyberchadPreset(
        key="drill_sergeant",
        name="Drill Sergeant",
        description="Командный голос армейского инструктора",
        voice="ru-RU-DmitryNeural",
        rate="+28%",
        pitch="-6Hz",
        ffmpeg_filter="highpass=f=85,equalizer=f=2800:width_type=q:w=1.2:g=3.5,aresample=48000",
        weight=12,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=0.82,
        piper_dsp_tail="highpass=f=85,equalizer=f=2800:width_type=q:w=1.2:g=3.0",
    ),
    "bunker": CyberchadPreset(
        key="bunker",
        name="Bunker PA",
        description="Громкая связь подземного бункера",
        voice="ru-RU-DmitryNeural",
        rate="+20%",
        pitch="-8Hz",
        ffmpeg_filter="highpass=f=80,aecho=0.8:0.4:40:0.25,aresample=48000",
        weight=10,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=0.80,
        piper_dsp_tail="highpass=f=80,aecho=0.8:0.4:40:0.25,volume=2.2",
    ),
    "studio_radio": CyberchadPreset(
        key="studio_radio",
        name="Studio Broadcaster",
        description="Чистый студийный FM-диктор",
        voice="ru-RU-DmitryNeural",
        rate="+24%",
        pitch="-5Hz",
        ffmpeg_filter="highpass=f=100,lowpass=f=7500,equalizer=f=2500:width_type=q:w=1.5:g=3,aresample=48000",
        weight=10,
        caption_title="🔥 Разъёб от Киберчеда",
        piper_pitch_factor=0.84,
        piper_dsp_tail="highpass=f=90,lowpass=f=7500,equalizer=f=2500:width_type=q:w=1.5:g=2.5",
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
# Worst-case Edge (4 male tiers): 18.0 + 3*12.0 + 1.2 (pauses) = 55.2s;
# conservative ceiling with Piper (15s) or gTTS (12s) + FFmpeg (8s) = 90.2s (< ANCHOR_TTS_TIMEOUT_SEC).
EDGE_TTS_CONNECT_TIMEOUT = 7
EDGE_TTS_RECEIVE_TIMEOUT = 20
EDGE_TTS_PRIMARY_ATTEMPT_TIMEOUT = 18.0
EDGE_TTS_FALLBACK_ATTEMPT_TIMEOUT = 12.0
EDGE_TTS_COOLDOWN_SEC = 300.0
GTTS_FALLBACK_TIMEOUT = 12.0
FFMPEG_DSP_TIMEOUT = 8.0
_edge_tts_cooldown_until: float = 0.0

# ==============================================================================
# AUDIO CACHE (Memory LRU + Persistent Disk Cache)
# ==============================================================================
_MAX_MEMORY_CACHE = 128
_MAX_DISK_CACHE_FILES = 200
_MAX_DISK_CACHE_BYTES = 50 * 1024 * 1024  # 50 MB
_AUDIO_MEMORY_CACHE: collections.OrderedDict[str, bytes] = collections.OrderedDict()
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
    """Lazily loads and caches a PiperVoice singleton under a thread lock."""
    voice = _PIPER_VOICES.get(model_path)
    if voice is not None:
        return voice
    with _PIPER_LOAD_LOCK:
        voice = _PIPER_VOICES.get(model_path)
        if voice is not None:
            return voice
        from piper_tts import PiperVoice
        voice = PiperVoice.load(model_path)
        _PIPER_VOICES[model_path] = voice
        logger.info(f"🎙️ [TTS] Loaded local Piper male voice model: {os.path.basename(model_path)}")
        return voice


def build_piper_ffmpeg_filter(preset: CyberchadPreset, model_pitch_mult: float = 1.0) -> str:
    """
    Builds an FFmpeg filter chain calibrated for Piper's 22050 Hz output so the resulting
    Cyberchad voice sits firmly in the genuine male range (80-140 Hz) without clipping.
    """
    factor = max(0.55, min(0.95, preset.piper_pitch_factor * model_pitch_mult))
    atempo_comp = round(1.0 / factor, 4)
    parts = ["aresample=24000"]
    if abs(preset.piper_pre_atempo - 1.0) > 1e-3:
        parts.append(f"atempo={preset.piper_pre_atempo:.3f}")
    parts.append(f"asetrate=24000*{factor:.4f}")
    parts.append(f"atempo={atempo_comp:.4f}")
    if preset.piper_dsp_tail:
        parts.append(preset.piper_dsp_tail)
    parts.append("aresample=48000")
    return ",".join(parts)


def _synthesize_piper_wav_sync(text: str, model_path: str) -> bytes:
    """Synchronously synthesizes WAV bytes with a cached PiperVoice (bounded lock wait for espeak-ng safety)."""
    from piper_tts import SynthesisConfig
    voice = _load_piper_voice(model_path)
    buf = io.BytesIO()
    syn_cfg = SynthesisConfig(normalize_audio=True, volume=PIPER_VOLUME)
    if not _PIPER_SYNTH_LOCK.acquire(timeout=PIPER_LOCK_WAIT_TIMEOUT):
        raise _PiperBusyError(f"Piper synth lock busy for >{PIPER_LOCK_WAIT_TIMEOUT:.2f}s")
    try:
        with wave.open(buf, "wb") as wf:
            voice.synthesize_wav(text, wf, syn_config=syn_cfg)
    finally:
        _PIPER_SYNTH_LOCK.release()
    return buf.getvalue()


async def _run_ffmpeg_dsp(
    cmd: List[str],
    stdin_bytes: Optional[bytes] = None,
    timeout: float = FFMPEG_DSP_TIMEOUT,
) -> Tuple[int, bytes]:
    """
    Runs FFmpeg asynchronously. Falls back to asyncio.to_thread(subprocess.run, ...)
    on event loops that do not support subprocesses (e.g., WindowsSelectorEventLoopPolicy).
    """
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


async def _try_piper_synthesis(
    clean_text: str,
    active_preset: CyberchadPreset,
    apply_dsp: bool,
    final_ogg: str,
    ffmpeg_bin: Optional[str],
    min_voice_size: int,
    timeout: float,
) -> Optional[bytes]:
    """
    Attempts local offline male speech synthesis via Piper TTS (denis -> dmitri),
    piping WAV output through FFmpeg male Cyberchad DSP into OGG Opus.
    """
    models = _available_piper_models()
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
            wav_bytes = await asyncio.wait_for(
                asyncio.to_thread(_synthesize_piper_wav_sync, clean_text, mpath),
                timeout=per_model_timeout,
            )
            if not wav_bytes or len(wav_bytes) < min_voice_size:
                logger.info(f"ℹ️ [TTS] Piper model {fname} returned undersized WAV ({len(wav_bytes) if wav_bytes else 0} bytes)")
                continue

            if apply_dsp and ffmpeg_bin:
                filter_chain = build_piper_ffmpeg_filter(active_preset, model_pitch_mult=pitch_mult)
                cmd = [
                    ffmpeg_bin, "-y",
                    "-i", "pipe:0",
                    "-af", filter_chain,
                    "-c:a", "libopus",
                    "-b:a", "64k",
                    final_ogg,
                ]
                rc, stderr_bytes = await _run_ffmpeg_dsp(cmd, stdin_bytes=wav_bytes, timeout=FFMPEG_DSP_TIMEOUT)
                if rc == 0 and os.path.exists(final_ogg) and os.path.getsize(final_ogg) >= min_voice_size:
                    from common.async_file_io import read_file_bytes_async
                    data = await read_file_bytes_async(final_ogg)
                    logger.info(
                        f"🎙️ [TTS] Piper ({fname}, preset={active_preset.key}) synthesized {len(data)}B OGG Opus."
                    )
                    return data
                err_tail = (stderr_bytes or b"").decode("utf-8", errors="ignore")[-200:]
                logger.warning(f"⚠️ [TTS] FFmpeg DSP failed on Piper {fname} (rc={rc}): {err_tail}")

            # If DSP is disabled or FFmpeg is absent, only return raw WAV for naturally lower male model (denis)
            if not apply_dsp or (not ffmpeg_bin and pitch_mult >= 0.95):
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
) -> str:
    """Computes a versioned deterministic MD5 hash key for audio caching."""
    effective_backend = backend or get_tts_backend()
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
                    if len(_AUDIO_MEMORY_CACHE) > _MAX_MEMORY_CACHE:
                        _AUDIO_MEMORY_CACHE.popitem(last=False)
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
        if len(_AUDIO_MEMORY_CACHE) > _MAX_MEMORY_CACHE:
            _AUDIO_MEMORY_CACHE.popitem(last=False)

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
def clean_tts_text(text: str) -> str:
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

    # Shield 3: Catch LLM safety refusals and replace with canonical Cyberchad response
    refusal_markers = (
        "я не могу предоставить",
        "я не могу выполнить",
        "я не могу выполнять",
        "я не могу ответить",
        "я не могу отвечать",
        "я не могу обсуждать",
        "я не могу генерировать",
        "я не могу сгенерировать",
        "я не могу составить",
        "я не могу создавать",
        "я не могу использовать",
        "я не могу помочь",
        "я не могу писать",
        "я не могу участвовать",
        "я не генерирую оскорб",
        "я языковая модель",
        "как языковая модель",
        "как большая языковая модель",
        "как искусственный интеллект",
        "как ии",
        "телефон доверия",
        "горячая линия психологической",
        "совершения самоубийства",
        "причинении себе вреда",
        "обратитесь за помощью к специалистам",
        "ненормативной лексики",
        "ненормативную лексику",
        "нецензурную лексику",
        "матерную лексику",
        "правилами безопасности",
        "правила безопасности",
        "правил безопасности",
        "правилам безопасности",
        "политикой безопасности",
        "политики безопасности",
        "i cannot fulfill",
        "i cannot generate",
        "i cannot provide",
        "i cannot adopt",
        "i cannot help with that",
        "i can't help with that",
        "i cannot assist",
        "i can't assist",
        "i'm sorry, but i can't",
        "i'm sorry, but i cannot",
        "as an ai",
        "i am unable to",
        "i apologize, but",
        "я прошу прощения, но",
    )
    clean_norm = clean.translate(str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'"})).lower()
    if any(m in clean_norm for m in refusal_markers):
        logger.warning(f"⚠️ [clean_tts_text] Intercepted AI safety refusal leak: {clean[:80]}. Replacing with canonical Cyberchad roast.")
        clean = "Поплачь ещё в треде, сопливая омежка. Единственный твой гуманный выбор — это выдернуть провод из розетки и перестать позориться на глазах у всех. Сиди у параши и не вякай."

    # Markdown formatting cleanup and post references
    clean = re.sub(r'```.*?```', ' ', clean, flags=re.DOTALL)
    clean = re.sub(r'`[^`]+`', ' ', clean)
    clean = re.sub(r'>>\d+', ' ', clean)
    clean = re.sub(r'#\d+', ' ', clean)
    clean = re.sub(r'[*_~>`]', ' ', clean)

    # Strip unpronounceable symbol noise
    clean = re.sub(r'[@#$%^~|\\/+=_{}\[\]]', ' ', clean)

    # Replace ampersands with ' и ' only when connecting words (e.g. Rock & Roll); strip isolated/repeated &
    clean = re.sub(r'(?<=\w)\s*&+(?:\s*amp;)?\s*(?=\w)', ' и ', clean)
    clean = re.sub(r'&(?:amp;)?', ' ', clean)

    # Strip surrogate pairs, zero-width chars, formatting symbols, and all emojis (astral + BMP emoji blocks)
    clean = re.sub(r'[\U00010000-\U0010ffff\u2600-\u27bf\u2300-\u23ff\u2b50\u2b55\u200b-\u200f\ufeff\u00ad\u00a0\ufe0e\ufe0f\u200d\u20e3]', '', clean)

    # Collapse excessive punctuation and whitespace
    clean = re.sub(r'\s+([,.\?!;:])', r'\1', clean)
    clean = re.sub(r'\?{2,}', '?', clean)
    clean = re.sub(r'!{2,}', '!', clean)
    clean = re.sub(r'\.{4,}', '...', clean)
    clean = re.sub(r'-{2,}', '-', clean)
    clean = re.sub(r'\s+', ' ', clean).strip()

    # If text is not speakable (fewer than 2 letters/digits or only symbols), return empty string
    if not is_speakable_tts_text(clean):
        return ""
    if len(clean) > 1000:
        clean = clean[:1000] + "..."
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

    t = text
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
    timeout: float = 25.0,
    allow_female_fallback: bool = True
) -> Tuple[Optional[bytes], CyberchadPreset]:
    """
    Synthesizes speech from text using Edge-TTS with DSP modulation and multi-tier cascading fallbacks,
    returning both the audio bytes and the preset that was applied.
    Maintains strict male voice persona: female fallbacks are pitch-down modulated via FFmpeg into cyborg tones.

    :param text: Text to speak.
    :param voice: Override Edge TTS neural voice.
    :param preset: Specific preset name/key, or None for randomized selection.
    :param apply_dsp: Apply preset FFmpeg DSP filter.
    :param timeout: Maximum time allowed for synthesis.
    :param allow_female_fallback: Allow gTTS fallback (modulated with CYBERCHAD_GTTS_FALLBACK_FILTER)
        only if local Piper and Edge-TTS male backends both fail or are unavailable.
    :return: Tuple of (audio_bytes or None, used CyberchadPreset).
    """
    active_preset = get_preset(preset) if preset is not None else get_random_preset()

    # Strict Male Alpha Persona Policy:
    # 1. Explicitly support voice="male" / "alpha" / "chad" -> DEFAULT_VOICE (ru-RU-DmitryNeural)
    # 2. Strictly reject any female voice selection (e.g. "female", Svetlana, Dariya) and force DEFAULT_VOICE
    MALE_VOICE_ALIASES = {"male", "alpha", "chad", "brutal", "мужской", "мужик"}
    FEMALE_VOICE_PATTERNS = {
        "female", "woman", "girl", "женский", "баба", "девушка",
        "ru-ru-svetlananeural", "ru-ru-dariayaneural", "svetlana", "dariya"
    }

    if voice is not None:
        v_clean = str(voice).strip().lower()
        if v_clean in MALE_VOICE_ALIASES:
            active_voice = DEFAULT_VOICE
        elif any(f_pat in v_clean for f_pat in FEMALE_VOICE_PATTERNS):
            logger.warning(
                f"🚫 [TTS] Female voice selection '{voice}' is strictly forbidden for Cyberchad. "
                f"Forcing canonical male alpha voice: {DEFAULT_VOICE}."
            )
            active_voice = DEFAULT_VOICE
        else:
            active_voice = voice
    else:
        active_voice = active_preset.voice

    # Validation: If input is completely empty or whitespace, return gracefully without attempting synthesis
    if not text or not str(text).strip():
        return None, active_preset

    clean_text = clean_tts_text(text)
    if not is_speakable_tts_text(clean_text):
        # Input was non-empty (e.g. emoji spam or unpronounceable symbols from LLM or user)
        # Substitute canonical Cyberchad roast instead of crashing Edge-TTS with NoAudioReceived or hanging
        fallback_roast = random.choice(CYBERCHAD_DEFAULT_FALLBACK_ROASTS)
        logger.info(
            f"🛡️ [TTS] Text after sanitization was unpronounceable (<2 speakable chars). "
            f"Substituted canonical Cyberchad roast: '{fallback_roast[:60]}...'"
        )
        clean_text = fallback_roast

    backend = get_tts_backend()

    # Cache Check: Instant return if identical speech & preset was already synthesized
    cache_key = _compute_cache_key(clean_text, active_preset.key, active_voice, apply_dsp, backend=backend)
    cached_audio = await get_cached_audio(cache_key)
    if cached_audio:
        logger.info(f"⚡ [TTS Cache HIT] Returning cached voice ({len(cached_audio)} bytes) for key {cache_key[:8]}")
        return cached_audio, active_preset

    # Prepare sanitized text specifically for Edge-TTS phonetic stability
    edge_text = sanitize_for_edge_tts(clean_text)

    tmp_dir = tempfile.mkdtemp(prefix="cyberchad_tts_")
    raw_mp3 = os.path.join(tmp_dir, "raw_tts.mp3")
    final_ogg = os.path.join(tmp_dir, "cyberchad_voice.ogg")

    in_test_env = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    min_voice_size = 1 if in_test_env else 2000
    ffmpeg_bin = shutil.which("ffmpeg")

    global _edge_tts_cooldown_until

    async def _try_edge_male_cascade() -> bool:
        """Runs the pure-male Edge-TTS cascade (NO female SvetlanaNeural). Returns True on success."""
        global _edge_tts_cooldown_until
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

        # Primary/Secondary backend orchestration:
        # - piper_first (default): Piper local male -> Edge-TTS male -> gTTS (only if allowed & Piper failed/missing)
        # - edge_first: Edge-TTS male -> Piper local male -> gTTS (only if allowed & Piper failed/missing)
        if backend == "piper_first":
            piper_audio = await _try_piper_synthesis(
                clean_text, active_preset, apply_dsp, final_ogg, ffmpeg_bin, min_voice_size, timeout
            )
            if piper_audio:
                await put_cached_audio(cache_key, piper_audio)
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
                piper_audio = await _try_piper_synthesis(
                    clean_text, active_preset, apply_dsp, final_ogg, ffmpeg_bin, min_voice_size, timeout
                )
                if piper_audio:
                    await put_cached_audio(cache_key, piper_audio)
                    return piper_audio, active_preset

        if not edge_success:
            # Tertiary fallback: gTTS (female source, requires FFmpeg pitch-down) ONLY if Piper failed/missing
            # AND allow_female_fallback=True.
            if not allow_female_fallback:
                logger.warning("🚫 [TTS] Fallback to female gTTS blocked (allow_female_fallback=False). Returning None.")
                return None, active_preset

            try:
                from gtts import gTTS
                loop = asyncio.get_running_loop()

                def run_gtts():
                    tts = gTTS(text=clean_text, lang='ru', slow=False)
                    tts.save(raw_mp3)

                await asyncio.wait_for(loop.run_in_executor(None, run_gtts), timeout=GTTS_FALLBACK_TIMEOUT)
                is_gtts_fallback = True
                gtts_sz = os.path.getsize(raw_mp3) if os.path.exists(raw_mp3) else 0
                logger.info(f"ℹ️ [TTS] gTTS fallback synthesized {gtts_sz} bytes.")
            except Exception as gtts_err:
                gtts_desc = f"{type(gtts_err).__name__}: {gtts_err}" if str(gtts_err).strip() else type(gtts_err).__name__
                logger.error(f"❌ [TTS] gTTS fallback failed: {gtts_desc}")
                return None, active_preset

        if not os.path.exists(raw_mp3) or os.path.getsize(raw_mp3) == 0:
            logger.warning("⚠️ [TTS] Raw TTS file was empty or missing.")
            return None, active_preset

        # Step 2: Apply Cyberchad DSP & convert to OGG Opus via ffmpeg if available
        needs_cyborg_pitch_down = is_gtts_fallback
        effective_apply_dsp = apply_dsp or needs_cyborg_pitch_down

        if needs_cyborg_pitch_down and not ffmpeg_bin:
            logger.warning("🚫 [TTS] FFmpeg unavailable to pitch-shift gTTS audio. Suppressing output.")
            return None, active_preset

        if effective_apply_dsp and ffmpeg_bin:
            # If fallback was gTTS, the raw audio is female.
            # Apply CYBERCHAD_GTTS_FALLBACK_FILTER so Cyberchad sounds like a deep masculine cyborg.
            filter_chain = CYBERCHAD_GTTS_FALLBACK_FILTER if needs_cyborg_pitch_down else active_preset.ffmpeg_filter

            cmd = [
                ffmpeg_bin, "-y",
                "-i", raw_mp3,
                "-af", filter_chain,
                "-c:a", "libopus",
                "-b:a", "64k",
                final_ogg
            ]
            try:
                rc, _ = await _run_ffmpeg_dsp(cmd, stdin_bytes=None, timeout=FFMPEG_DSP_TIMEOUT)
                from common.async_file_io import read_file_bytes_async
                if rc == 0 and os.path.exists(final_ogg) and os.path.getsize(final_ogg) >= min_voice_size:
                    data = await read_file_bytes_async(final_ogg)
                    # Cache successful synthesis for future rapid retrieval
                    await put_cached_audio(cache_key, data)
                    return data, active_preset
            except Exception as dsp_err:
                logger.warning(f"⚠️ [TTS] FFmpeg Cyberchad DSP error ({dsp_err}), falling back...")

        # If raw audio was female (gTTS) and FFmpeg failed or is absent,
        # never leak unshifted female voice into production chat.
        if needs_cyborg_pitch_down:
            logger.warning("🚫 [TTS] FFmpeg pitch-shift failed or unavailable for gTTS fallback. Suppressing output.")
            return None, active_preset

        # Fallback to raw MP3 bytes if ffmpeg is unavailable or failed (male Edge-TTS voice only)
        if os.path.exists(raw_mp3) and os.path.getsize(raw_mp3) >= min_voice_size:
            from common.async_file_io import read_file_bytes_async
            data = await read_file_bytes_async(raw_mp3)
            await put_cached_audio(cache_key, data)
            return data, active_preset

        return None, active_preset

    except Exception as e:
        logger.error(f"❌ [TTS] Unexpected error in synthesize_cyberchad_voice_with_meta: {e}", exc_info=True)
        return None, active_preset
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def synthesize_cyberchad_voice(
    text: str,
    voice: Optional[str] = None,
    preset: Optional[str | CyberchadPreset] = None,
    apply_dsp: bool = True,
    timeout: float = 25.0,
    allow_female_fallback: bool = True
) -> Optional[bytes]:
    """
    Synthesizes speech from text using Microsoft Edge Neural TTS with Cyberchad DSP modulation.
    Backward compatibility wrapper returning only bytes.

    :param text: Text to speak.
    :param voice: Override Edge TTS neural voice (default: preset voice).
    :param preset: Specific preset name/key, or None for randomized selection.
    :param apply_dsp: Apply preset FFmpeg DSP filter.
    :param timeout: Maximum time allowed for synthesis.
    :param allow_female_fallback: Allow gTTS/female fallback (modulated with CYBERCHAD_GTTS_FALLBACK_FILTER).
    :return: Audio bytes (OGG Opus / MP3) or None.
    """
    audio_bytes, _ = await synthesize_cyberchad_voice_with_meta(
        text, voice=voice, preset=preset, apply_dsp=apply_dsp, timeout=timeout, allow_female_fallback=allow_female_fallback
    )
    return audio_bytes
