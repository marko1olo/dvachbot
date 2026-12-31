# -*- coding: utf-8 -*-
"""
tests/test_digest_voice_and_tts_meta.py
Regression & unit tests for:
1. Real TTS backend winner telemetry via get_last_tts_meta() (common/tts_engine.py + anchor_bot.py).
2. 25-second oldfag_2007 radio voice recap in daily_digest.py.
"""

from __future__ import annotations

import os
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import anchor_bot
import common.tts_engine as tts_engine
import daily_digest
from daily_digest import (
    DailyReactionStats,
    build_digest_voice_script,
    publish_daily_digest,
    publish_digest_voice_recap,
)


def _sample_stats(**overrides) -> DailyReactionStats:
    base = dict(
        digest_date="2026-12-30",
        start_ts=1767052800.0,
        end_ts=1767139200.0,
        total_posts=142,
        total_reactions=830,
        positive_reactions_total=310,
        laugh_reactions_total=190,
        negative_reactions_total=180,
        thinking_reactions_total=95,
        drama_reactions_total=55,
        based_op_id=987654321,
        based_op_reactions=64,
        clown_id=876543210,
        clown_reactions=41,
        sacred_pasta_post_num=55443,
        sacred_pasta_author_id=765432109,
        sacred_pasta_reactions=27,
        sacred_pasta_snippet="Думал, что нашел смысл, а это просто ночной тред про пельмени.",
    )
    base.update(overrides)
    return DailyReactionStats(**base)


# =============================================================================
# 1. REAL TTS BACKEND TELEMETRY
# =============================================================================


@pytest.mark.asyncio
async def test_tts_meta_records_gemini_winner_without_breaking_2tuple():
    preset = tts_engine.CYBERCHAD_PRESETS["studio_radio"]
    with patch.object(tts_engine, "get_cached_audio", new_callable=AsyncMock, return_value=None), \
         patch.object(tts_engine, "_should_try_gemini_tts", return_value=True), \
         patch.object(
             tts_engine,
             "_try_gemini_tts",
             new_callable=AsyncMock,
             return_value=(b"OggS_gemini_ok", "gemini-3.8-flash-tts:Algenib"),
         ):
        res = await tts_engine.synthesize_cyberchad_voice_with_meta(
            "Проверка связи, радио Бэ.",
            preset=preset,
            persona_id="oldfag_2007",
            allow_female_fallback=False,
        )

    assert isinstance(res, tuple) and len(res) == 2
    assert res[0] == b"OggS_gemini_ok"
    assert res[1].key == "studio_radio"
    assert tts_engine.get_last_tts_meta() == "gemini-3.8-flash-tts:Algenib"


@pytest.mark.asyncio
async def test_tts_meta_records_piper_winner():
    async def fake_piper(*args, _used_model_out=None, **kwargs):
        if _used_model_out is not None:
            _used_model_out.append("ru_RU-ruslan-medium.onnx")
        return b"OggS_piper_ok"

    with patch.object(tts_engine, "get_cached_audio", new_callable=AsyncMock, return_value=None), \
         patch.object(tts_engine, "put_cached_audio", new_callable=AsyncMock), \
         patch.object(tts_engine, "get_tts_backend", return_value="piper_first"), \
         patch.object(tts_engine, "_should_try_gemini_tts", return_value=False), \
         patch.object(tts_engine, "_try_piper_synthesis", side_effect=fake_piper):
        audio, _ = await tts_engine.synthesize_cyberchad_voice_with_meta(
            "Проверка пайпера.",
            preset="classic",
            persona_id="cyberchad",
            allow_female_fallback=False,
        )

    assert audio == b"OggS_piper_ok"
    assert tts_engine.get_last_tts_meta() == "piper:ru_RU-ruslan-medium.onnx"


@pytest.mark.asyncio
async def test_tts_meta_records_actual_edge_fallback_voice():
    class FakeCommunicate:
        def __init__(self, text, voice, **kwargs):
            self.voice = voice

        async def save(self, path):
            if self.voice != tts_engine.EDGE_MALE_FALLBACK_VOICES[0]:
                raise RuntimeError("No audio was received")
            with open(path, "wb") as f:
                f.write(b"ID3_edge_brian_ok")

    fake_edge_mod = types.SimpleNamespace(Communicate=FakeCommunicate)
    with patch.dict(sys.modules, {"edge_tts": fake_edge_mod}), \
         patch.object(tts_engine, "get_cached_audio", new_callable=AsyncMock, return_value=None), \
         patch.object(tts_engine, "put_cached_audio", new_callable=AsyncMock), \
         patch.object(tts_engine, "get_tts_backend", return_value="piper_first"), \
         patch.object(tts_engine, "_should_try_gemini_tts", return_value=False), \
         patch.object(tts_engine, "_try_piper_synthesis", new_callable=AsyncMock, return_value=None), \
         patch.object(tts_engine.shutil, "which", return_value=None):
        audio, _ = await tts_engine.synthesize_cyberchad_voice_with_meta(
            "Проверка запасного голоса эдж.",
            preset="classic",
            persona_id="cyberchad",
            apply_dsp=False,
            allow_female_fallback=False,
        )

    assert audio == b"ID3_edge_brian_ok"
    assert tts_engine.get_last_tts_meta() == f"edge:{tts_engine.EDGE_MALE_FALLBACK_VOICES[0]}"


@pytest.mark.asyncio
async def test_tts_meta_records_gtts_female_clean_and_resets_to_none():
    class FakeGTTS:
        def __init__(self, text, lang, slow=False):
            pass

        def save(self, path):
            with open(path, "wb") as f:
                f.write(b"ID3_waifu_gtts_clean")

    fake_gtts_mod = types.SimpleNamespace(gTTS=FakeGTTS)
    with patch.dict(sys.modules, {"gtts": fake_gtts_mod}), \
         patch.object(tts_engine, "get_cached_audio", new_callable=AsyncMock, return_value=None), \
         patch.object(tts_engine, "put_cached_audio", new_callable=AsyncMock), \
         patch.object(tts_engine, "_should_try_gemini_tts", return_value=False), \
         patch.object(tts_engine, "_try_piper_female_synthesis", new_callable=AsyncMock, return_value=None), \
         patch.object(tts_engine.shutil, "which", return_value=None), \
         patch.dict(sys.modules, {"edge_tts": types.SimpleNamespace(Communicate=MagicMock(side_effect=RuntimeError("down")))}):
        audio, _ = await tts_engine.synthesize_cyberchad_voice_with_meta(
            "Приветик, проверка.",
            persona_id="waifu",
            apply_dsp=False,
        )

    assert audio == b"ID3_waifu_gtts_clean"
    assert tts_engine.get_last_tts_meta() == "gtts_female_clean"

    # Subsequent empty call must clear prior meta to "none" (no stale leak)
    empty_audio, _ = await tts_engine.synthesize_cyberchad_voice_with_meta("   ", persona_id="waifu")
    assert empty_audio is None
    assert tts_engine.get_last_tts_meta() == "none"

    # All backends failing with allow_female_fallback=False also records "none"
    with patch.object(tts_engine, "get_cached_audio", new_callable=AsyncMock, return_value=None), \
         patch.object(tts_engine, "_should_try_gemini_tts", return_value=False), \
         patch.object(tts_engine, "_try_piper_synthesis", new_callable=AsyncMock, return_value=None), \
         patch.dict(sys.modules, {"edge_tts": types.SimpleNamespace(Communicate=MagicMock(side_effect=RuntimeError("down")))}):
        failed_audio, _ = await tts_engine.synthesize_cyberchad_voice_with_meta(
            "Нельзя женский фолбек.",
            persona_id="cyberchad",
            allow_female_fallback=False,
        )
    assert failed_audio is None
    assert tts_engine.get_last_tts_meta() == "none"


@pytest.mark.asyncio
async def test_anchor_bot_logs_real_tts_meta_from_contextvar(capsys):
    import json
    from common.persona_roster import get_persona_spec
    from common import cyberchad_coordinator as coordinator

    spec = get_persona_spec("oldfag_2007")
    short_profile = dict(coordinator.VOICE_LENGTH_PROFILES["short_10s"])
    llm_json = json.dumps(
        {
            "reply": True,
            "target_post_num": 1004,
            "text": "Искать карбюратор на генератор по гаражам — отличное занятие до весны.",
        },
        ensure_ascii=False,
    )
    sample_ctx = (
        "=== [БЛОК 3: ИСТОРИЯ ЧАТА] ===\n"
        "• >>1004 Анон [a1b2]: Купил старый генератор на дачу и теперь ищу карбюратор в гаражах.\n"
    )

    async def fake_synth_2tuple(*args, **kwargs):
        tts_engine._LAST_TTS_BACKEND_META.set("piper:ru_RU-ruslan-medium.onnx")
        return (b"OggS" + b"\x00" * 120, tts_engine.CYBERCHAD_PRESETS["studio_radio"])

    with patch("anchor_bot.pick_voice_length_profile", return_value=short_profile), \
         patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value=llm_json), \
         patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", side_effect=fake_synth_2tuple), \
         patch("common.bot_helpers.process_new_post", new_callable=AsyncMock):
        ok = await anchor_bot.fire_anchor_post(
            AsyncMock(), "b", "ru", sample_ctx, persona=spec
        )

    assert ok is True
    out = capsys.readouterr().out
    submitted_lines = [line for line in out.splitlines() if "Voice post submitted" in line]
    assert len(submitted_lines) == 1
    assert "tts=piper:ru_RU-ruslan-medium.onnx" in submitted_lines[0]
    assert "gemini_voice=" not in submitted_lines[0]


# =============================================================================
# 2. DAILY DIGEST RADIO VOICE RECAP
# =============================================================================


def test_build_digest_voice_script_full_and_anonymous():
    stats = _sample_stats()
    commentary = {
        "based_op": "<b>Красавчик</b> 🔥 @secret_nick забрал тред у 999888777. Второе предложение.",
        "clown": "💩 Сажа летела знатно, Анон [4321] не увернулся.",
        "sacred_pasta": "📺 Пост #55443 заставил задуматься о вечном.",
    }

    script = build_digest_voice_script(stats, commentary=commentary)

    assert 60 < len(script) <= 480
    assert "<" not in script and ">" not in script
    for ch in ("🔥", "💩", "📻", "📺"):
        assert ch not in script
    for forbidden in ("@secret_nick", "987654321", "876543210", "765432109", "999888777", "55443", "[4321]"):
        assert forbidden not in script
    lower = script.lower()
    assert "142" in script and "830" in script
    for token in ("одобрение", "угар", "сажа", "мысли", "драма", "базированный оп", "обосрамс", "священная паста"):
        assert token in lower


def test_build_digest_voice_script_truncation_empty_and_large_reaction_count():
    stats = _sample_stats(total_reactions=12345)
    long_commentary = {
        "based_op": "Очень длинный вердикт " * 30,
        "clown": "Ещё более длинный вердикт " * 30,
        "sacred_pasta": "Третий огромный вердикт " * 30,
    }
    script = build_digest_voice_script(stats, commentary=long_commentary)
    assert len(script) <= 480
    assert "12345" in script

    empty_script = build_digest_voice_script(
        _sample_stats(
            total_posts=0,
            total_reactions=0,
            positive_reactions_total=0,
            laugh_reactions_total=0,
            negative_reactions_total=0,
            thinking_reactions_total=0,
            drama_reactions_total=0,
            based_op_id=None,
            based_op_reactions=0,
            clown_id=None,
            clown_reactions=0,
            sacred_pasta_post_num=None,
            sacred_pasta_author_id=None,
            sacred_pasta_reactions=0,
        )
    )
    assert 20 < len(empty_script) <= 480
    assert "ни постов, ни реакций" in empty_script.lower()


@pytest.mark.asyncio
async def test_publish_digest_voice_recap_uses_oldfag_and_sends_voice(monkeypatch):
    monkeypatch.setenv("DAILY_DIGEST_VOICE_ENABLED", "1")
    fake_bot = AsyncMock()
    stats = _sample_stats()
    mock_synth = AsyncMock(return_value=(b"OggS" + b"\x00" * 64, tts_engine.CYBERCHAD_PRESETS["studio_radio"]))

    with patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", mock_synth):
        ok = await publish_digest_voice_recap(
            fake_bot,
            -1001234567890,
            stats,
            commentary={"based_op": "Редкостная вменяемость."},
            stream="ru",
            reply_to_message_id=42,
        )

    assert ok is True
    mock_synth.assert_awaited_once()
    args, kwargs = mock_synth.call_args
    assert isinstance(args[0], str) and len(args[0]) <= 480
    assert kwargs["persona_id"] == "oldfag_2007"
    assert kwargs["allow_female_fallback"] is False
    assert kwargs["max_tts_chars"] == 480
    assert kwargs["timeout"] == 45.0

    fake_bot.send_voice.assert_awaited_once()
    sv_kwargs = fake_bot.send_voice.call_args.kwargs
    assert sv_kwargs["chat_id"] == -1001234567890
    assert sv_kwargs["caption"] == "📻 Сводка /b/"
    assert sv_kwargs["reply_to_message_id"] == 42
    assert sv_kwargs["voice"].filename == "digest_radio.ogg"


@pytest.mark.asyncio
async def test_publish_digest_voice_recap_env_disable_error_and_pytest_guard(monkeypatch):
    stats = _sample_stats()
    fake_bot = AsyncMock()
    mock_synth = AsyncMock(side_effect=RuntimeError("tts boom"))

    # Disabled via env flag
    monkeypatch.setenv("DAILY_DIGEST_VOICE_ENABLED", "0")
    with patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", mock_synth):
        assert await publish_digest_voice_recap(fake_bot, -1001, stats) is False
    mock_synth.assert_not_awaited()
    fake_bot.send_voice.assert_not_awaited()

    # Enabled, TTS error swallowed
    monkeypatch.setenv("DAILY_DIGEST_VOICE_ENABLED", "1")
    with patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", mock_synth):
        assert await publish_digest_voice_recap(fake_bot, -1001, stats) is False
    mock_synth.assert_awaited_once()
    fake_bot.send_voice.assert_not_awaited()

    # Real (unmocked) TTS skipped automatically under PYTEST_CURRENT_TEST
    assert os.getenv("PYTEST_CURRENT_TEST")
    assert await publish_digest_voice_recap(fake_bot, -1001, stats) is False
    fake_bot.send_voice.assert_not_awaited()


@pytest.mark.asyncio
async def test_publish_daily_digest_survives_voice_failure_and_forwards_int_reply_id():
    stats = _sample_stats()
    mock_bot = AsyncMock()
    mock_bot.send_message.return_value = SimpleNamespace(message_id=77)
    voice_mock = AsyncMock(side_effect=RuntimeError("voice timeout"))

    with patch.object(daily_digest, "publish_digest_voice_recap", voice_mock):
        ok = await publish_daily_digest(mock_bot, stats, target_chat_id=-100999111)

    assert ok is True
    mock_bot.send_message.assert_awaited_once()
    voice_mock.assert_awaited_once()
    assert voice_mock.call_args.kwargs["reply_to_message_id"] == 77

    # Non-int message_id (e.g. AsyncMock) is normalized to None
    mock_bot.send_message.return_value = AsyncMock()
    voice_mock.reset_mock()
    voice_mock.side_effect = None
    voice_mock.return_value = True
    with patch.object(daily_digest, "publish_digest_voice_recap", voice_mock):
        ok2 = await publish_daily_digest(mock_bot, stats, target_chat_id=-100999111)
    assert ok2 is True
    assert voice_mock.call_args.kwargs["reply_to_message_id"] is None
