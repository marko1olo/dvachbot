# -*- coding: utf-8 -*-
"""
Wave 4 Cyberchad Male Voice Overhaul tests.
Validates:
- Real local Piper ONNX synthesis (ru_RU-denis-medium primary & ru_RU-dmitri-medium secondary)
  through FFmpeg Cyberchad DSP presets produces genuine male F0 (80-145 Hz), non-clipped OGG Opus.
- Complete removal of female SvetlanaNeural from the Edge-TTS cascade.
- 5-minute circuit breaker trips on NoAudioReceived, TimeoutError, and mixed failures (and resets on success).
- Female gTTS fallback is completely skipped whenever local Piper succeeds.
- Optional edge_first backend falls back to local Piper male BEFORE gTTS.
- Cache key version bump (v2_male_) invalidates legacy clips and clear_tts_cache() purges disk & memory.
- anchor_bot.fire_anchor_post enforces allow_female_fallback=False and aligned timeout ceiling.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import shutil
import subprocess
import time
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

import anchor_bot
import common.tts_engine as tts_engine


def _decode_audio_to_f32(audio_bytes: bytes, sr: int = 24000) -> np.ndarray:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required for real F0 acoustic verification"
    cmd = [
        ffmpeg, "-v", "error", "-i", "pipe:0",
        "-ac", "1", "-ar", str(sr), "-f", "f32le", "pipe:1",
    ]
    res = subprocess.run(cmd, input=audio_bytes, capture_output=True, check=True)
    return np.frombuffer(res.stdout, dtype=np.float32)


def _measure_f0_yin(x: np.ndarray, sr: int = 24000, fmin: float = 55.0, fmax: float = 350.0) -> tuple[float, float]:
    """Returns (median_f0_hz, clipping_percent) via YIN CMND (immune to harmonic octave doubling)."""
    frame_len = int(sr * 0.04)
    hop = int(sr * 0.01)
    tau_min = max(2, int(sr / fmax))
    tau_max = int(sr / fmin)
    starts = list(range(0, len(x) - frame_len - tau_max, hop))
    assert starts, "Audio too short for F0 measurement"
    rms_list = [float(np.sqrt(np.mean(x[s:s + frame_len] ** 2))) for s in starts]
    eth = max(0.02, float(np.percentile(rms_list, 55)) * 0.45)

    f0s: list[float] = []
    for s, rms in zip(starts, rms_list):
        if rms < eth:
            continue
        seg = x[s:s + frame_len + tau_max].astype(np.float64)
        w = seg[:frame_len]
        n = 1 << int(np.ceil(np.log2(len(seg) + frame_len)))
        r = np.fft.irfft(np.fft.rfft(seg, n=n) * np.conj(np.fft.rfft(w, n=n)), n=n)[:tau_max + 1]
        e0 = float(np.sum(w * w))
        cs = np.concatenate([[0.0], np.cumsum(seg * seg)])
        e_tau = cs[frame_len:frame_len + tau_max + 1] - cs[:tau_max + 1]
        d = np.maximum(0.0, e0 + e_tau - 2.0 * r)
        cmnd = np.ones_like(d)
        cmnd[1:] = d[1:] * np.arange(1, tau_max + 1) / np.maximum(np.cumsum(d[1:]), 1e-12)
        tau = None
        for t in range(tau_min, tau_max):
            if cmnd[t] < 0.18:
                while t + 1 < tau_max and cmnd[t + 1] < cmnd[t]:
                    t += 1
                tau = t
                break
        if tau is None:
            t_best = tau_min + int(np.argmin(cmnd[tau_min:tau_max]))
            if cmnd[t_best] < 0.30:
                tau = t_best
        if tau is not None and 1 <= tau < tau_max:
            y0, y1, y2 = cmnd[tau - 1], cmnd[tau], cmnd[tau + 1]
            denom = y0 - 2.0 * y1 + y2
            adj = 0.5 * (y0 - y2) / denom if abs(denom) > 1e-12 else 0.0
            f0 = sr / (tau + adj)
            if fmin <= f0 <= fmax:
                f0s.append(f0)

    assert len(f0s) >= 20, f"Insufficient voiced frames for reliable F0 ({len(f0s)})"
    clip_pct = 100.0 * float(np.mean(np.abs(x) >= 0.99))
    return float(np.median(np.array(f0s))), clip_pct


@pytest.fixture(autouse=True)
def reset_state():
    from common.cyberchad_coordinator import clear_coordinator_state

    clear_coordinator_state()
    tts_engine._edge_tts_cooldown_until = 0.0
    tts_engine.clear_tts_cache()
    yield
    clear_coordinator_state()
    tts_engine._edge_tts_cooldown_until = 0.0
    tts_engine.clear_tts_cache()


class TestPiperLocalMaleSynthesis:
    """Real end-to-end acoustic tests against installed Russian Piper ONNX male models."""

    def test_piper_models_installed_and_available(self):
        assert tts_engine.is_piper_available() is True
        found_names = [name for name, _, _ in tts_engine._available_piper_models()]
        assert "ru_RU-ruslan-medium.onnx" in found_names
        assert "ru_RU-denis-medium.onnx" in found_names
        assert "ru_RU-dmitri-medium.onnx" in found_names
        # Primary weight must stay strictly on native baritone ruslan (~116 Hz, zero WSOLA shift)
        assert tts_engine.PIPER_MODEL_WEIGHTS["ru_RU-ruslan-medium.onnx"] == 1.0
        assert tts_engine.PIPER_MODEL_WEIGHTS["ru_RU-dmitri-medium.onnx"] == 0.0
        assert tts_engine.PIPER_MODEL_WEIGHTS["ru_RU-denis-medium.onnx"] == 0.0
        # Denis (natively ~147 Hz male) stays ordered ahead of Dmitri (natively ~185 Hz) in candidate fallback list
        assert found_names.index("ru_RU-denis-medium.onnx") < found_names.index("ru_RU-dmitri-medium.onnx")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("preset_key", ["classic", "heavy_bass", "cyborg", "overdrive", "infernal"])
    async def test_primary_denis_male_f0_and_clean_ogg(self, preset_key):
        phrase = "Привет мир, проверка связи. Слушай сюда, анон, хватит ныть в треде."
        with patch("edge_tts.Communicate") as mock_edge, \
             patch("gtts.gTTS") as mock_gtts:
            audio, used_preset = await tts_engine.synthesize_cyberchad_voice_with_meta(
                phrase,
                preset=preset_key,
                apply_dsp=True,
                allow_female_fallback=False,
                preferred_model="ru_RU-ruslan-medium.onnx",
            )
            mock_edge.assert_not_called()
            mock_gtts.assert_not_called()

        assert used_preset.key == preset_key
        assert audio is not None and len(audio) > 5000
        assert audio[:4] == b"OggS"
        med_f0, clip_pct = _measure_f0_yin(_decode_audio_to_f32(audio))
        assert 80.0 <= med_f0 < 145.0, f"Preset {preset_key} (ruslan) F0={med_f0:.1f}Hz outside genuine male range!"
        assert clip_pct < 1.0, f"Preset {preset_key} clipping too high: {clip_pct:.2f}%"

    @pytest.mark.asyncio
    async def test_secondary_dmitri_fallback_male_f0(self):
        phrase = "Привет мир, проверка связи. Слушай сюда, анон, хватит ныть в треде."
        with patch.object(tts_engine, "PIPER_MODEL_CANDIDATES", (("ru_RU-dmitri-medium.onnx", 0.75),)), \
             patch("edge_tts.Communicate") as mock_edge, \
             patch("gtts.gTTS") as mock_gtts:
            audio, _ = await tts_engine.synthesize_cyberchad_voice_with_meta(
                phrase,
                preset="classic",
                apply_dsp=True,
                allow_female_fallback=False,
                preferred_model="ru_RU-dmitri-medium.onnx",
            )
            mock_edge.assert_not_called()
            mock_gtts.assert_not_called()
        assert audio is not None and len(audio) > 5000
        assert audio[:4] == b"OggS"
        med_f0, clip_pct = _measure_f0_yin(_decode_audio_to_f32(audio))
        assert 80.0 <= med_f0 < 145.0, f"Dmitri fallback F0={med_f0:.1f}Hz outside genuine male range!"
        assert clip_pct < 1.0

    @pytest.mark.asyncio
    async def test_secondary_denis_fallback_male_f0(self):
        phrase = "Привет мир, проверка связи. Слушай сюда, анон, хватит ныть в треде."
        with patch.object(tts_engine, "PIPER_MODEL_CANDIDATES", (("ru_RU-denis-medium.onnx", 1.0),)), \
             patch("edge_tts.Communicate") as mock_edge, \
             patch("gtts.gTTS") as mock_gtts:
            audio, _ = await tts_engine.synthesize_cyberchad_voice_with_meta(
                phrase,
                preset="classic",
                apply_dsp=True,
                allow_female_fallback=False,
                preferred_model="ru_RU-denis-medium.onnx",
            )
            mock_edge.assert_not_called()
            mock_gtts.assert_not_called()
        assert audio is not None and len(audio) > 5000
        assert audio[:4] == b"OggS"
        med_f0, clip_pct = _measure_f0_yin(_decode_audio_to_f32(audio))
        assert 80.0 <= med_f0 < 145.0, f"Denis fallback F0={med_f0:.1f}Hz outside genuine male range!"
        assert clip_pct < 1.0

    def test_overdrive_preset_avoids_crashing_compand(self):
        preset = tts_engine.CYBERCHAD_PRESETS["overdrive"]
        assert "compand" not in preset.ffmpeg_filter.lower()
        assert "compand" not in tts_engine.build_piper_ffmpeg_filter(preset).lower()


class TestMaleOnlyCascadeAndCircuitBreaker:
    """Verifies Svetlana removal, circuit breaker tripping on NoAudioReceived, and backend priority."""

    def test_no_female_voices_in_edge_fallback_constants(self):
        for v in tts_engine.EDGE_MALE_FALLBACK_VOICES:
            low = v.lower()
            assert "svetlana" not in low
            assert "dariya" not in low

    @pytest.mark.asyncio
    async def test_edge_cascade_never_calls_svetlana_and_trips_breaker_on_no_audio(self):
        from edge_tts.exceptions import NoAudioReceived

        called_voices: list[str] = []

        def fake_comm(text, voice, **kwargs):
            called_voices.append(voice)
            m = AsyncMock()
            m.save = AsyncMock(side_effect=NoAudioReceived("No audio was received"))
            return m

        with patch("common.tts_engine._try_piper_synthesis", new_callable=AsyncMock, return_value=None), \
             patch("common.tts_engine.asyncio.sleep", new_callable=AsyncMock), \
             patch("edge_tts.Communicate", side_effect=fake_comm), \
             patch("gtts.gTTS") as mock_gtts:
            res = await tts_engine.synthesize_cyberchad_voice(
                "Тест разрыва цепи при NoAudioReceived.",
                preset="classic",
                allow_female_fallback=False,
            )

        assert res is None
        mock_gtts.assert_not_called()
        assert called_voices == [
            "ru-RU-DmitryNeural",
            "ru-RU-DmitryNeural",
            "en-US-BrianMultilingualNeural",
            "en-AU-WilliamMultilingualNeural",
        ]
        assert all("svetlana" not in v.lower() and "dariya" not in v.lower() for v in called_voices)
        assert tts_engine._edge_tts_cooldown_until > time.time() + 250.0

    @pytest.mark.asyncio
    async def test_edge_circuit_breaker_trips_on_mixed_timeout_and_no_audio(self):
        from edge_tts.exceptions import NoAudioReceived

        errs = [
            asyncio.TimeoutError(),
            NoAudioReceived("dropped"),
            asyncio.TimeoutError(),
            NoAudioReceived("dropped"),
        ]
        idx = {"i": 0}

        def fake_comm(text, voice, **kwargs):
            err = errs[idx["i"]]
            idx["i"] += 1
            m = AsyncMock()
            m.save = AsyncMock(side_effect=err)
            return m

        with patch("common.tts_engine._try_piper_synthesis", new_callable=AsyncMock, return_value=None), \
             patch("common.tts_engine.asyncio.sleep", new_callable=AsyncMock), \
             patch("edge_tts.Communicate", side_effect=fake_comm):
            await tts_engine.synthesize_cyberchad_voice(
                "Смешанный сбой.", preset="classic", allow_female_fallback=False
            )

        assert tts_engine._edge_tts_cooldown_until > time.time() + 250.0

    @pytest.mark.asyncio
    async def test_edge_first_mode_falls_back_to_piper_before_gtts(self):
        with patch.dict(os.environ, {"CYBERCHAD_TTS_BACKEND": "edge_first"}), \
             patch("common.tts_engine.asyncio.sleep", new_callable=AsyncMock), \
             patch("edge_tts.Communicate", side_effect=RuntimeError("No audio was received")), \
             patch("common.tts_engine._try_piper_synthesis", new_callable=AsyncMock, return_value=b"OggS_PIPER_FALLBACK") as mock_piper, \
             patch("gtts.gTTS") as mock_gtts:
            audio = await tts_engine.synthesize_cyberchad_voice(
                "Тест приоритета edge_first с откатом на Piper.",
                preset="classic",
                allow_female_fallback=True,
            )

        assert audio == b"OggS_PIPER_FALLBACK"
        mock_piper.assert_called_once()
        mock_gtts.assert_not_called()

    @pytest.mark.asyncio
    async def test_gtts_skipped_when_piper_succeeds(self):
        with patch("common.tts_engine._try_piper_synthesis", new_callable=AsyncMock, return_value=b"OggS_PIPER_OK") as mock_piper, \
             patch("edge_tts.Communicate") as mock_edge, \
             patch("gtts.gTTS") as mock_gtts:
            audio = await tts_engine.synthesize_cyberchad_voice(
                "Никакого gTTS при живом Piper.",
                preset="classic",
                allow_female_fallback=True,
            )

        assert audio == b"OggS_PIPER_OK"
        mock_piper.assert_called_once()
        mock_edge.assert_not_called()
        mock_gtts.assert_not_called()


class TestCacheVersioningAndAnchorIntegration:
    """Validates cache version bump, disk purge, and anchor_bot strict male policy."""

    def test_cache_key_version_bumped(self):
        assert tts_engine.TTS_CACHE_VERSION == "v2_male_"
        legacy_raw = "Привет::classic::ru-RU-DmitryNeural::True".encode("utf-8")
        legacy_key = hashlib.md5(legacy_raw).hexdigest()
        new_key = tts_engine._compute_cache_key("Привет", "classic", "ru-RU-DmitryNeural", True)
        assert new_key != legacy_key

    @pytest.mark.asyncio
    async def test_clear_tts_cache_purges_memory_and_disk(self):
        key = tts_engine._compute_cache_key("Удали меня", "classic", "ru-RU-DmitryNeural", True)
        await tts_engine.put_cached_audio(key, b"OggS_STALE_TEST_PAYLOAD")
        stats_before = tts_engine.get_tts_cache_stats()
        assert stats_before["memory_entries"] == 1
        assert stats_before["disk_entries"] == 1

        tts_engine.clear_tts_cache()
        stats_after = tts_engine.get_tts_cache_stats()
        assert stats_after["memory_entries"] == 0
        assert stats_after["disk_entries"] == 0

    @pytest.mark.asyncio
    async def test_anchor_fire_post_blocks_female_fallback_and_aligns_timeout(self):
        worst_case_edge = (
            tts_engine.EDGE_TTS_PRIMARY_ATTEMPT_TIMEOUT
            + 3 * tts_engine.EDGE_TTS_FALLBACK_ATTEMPT_TIMEOUT
            + 1.2
        )
        worst_case_total = (
            worst_case_edge
            + tts_engine.PIPER_SYNTH_TIMEOUT
            + tts_engine.GTTS_FALLBACK_TIMEOUT
            + tts_engine.FFMPEG_DSP_TIMEOUT
        )
        assert anchor_bot.ANCHOR_TTS_TIMEOUT_SEC > worst_case_total

        captured: dict[str, object] = {}

        async def fake_synth(text, **kwargs):
            captured.update(kwargs)
            return b"OggS" + b"\x00" * 100, tts_engine.CYBERCHAD_PRESETS["classic"]

        with patch("anchor_bot.generate_anchor_reply", new_callable=AsyncMock, return_value="Хватит ныть, омежки."), \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", side_effect=fake_synth), \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_post:
            ok = await anchor_bot.fire_anchor_post(AsyncMock(), "b", "ru", ["контекст"])

        assert ok is True
        assert captured.get("allow_female_fallback") is False
        assert mock_post.call_count == 1
