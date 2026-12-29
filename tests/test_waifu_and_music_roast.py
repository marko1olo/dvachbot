# -*- coding: utf-8 -*-
"""
Tests for Worker 4: Female Waifu Voice Unlock, Cyber-Waifu Persona,
and Music Roast Cleanup + Varied Review Modes.
"""
from __future__ import annotations

import io
import os
import random
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import ai_manager
import common.tts_engine as tts_engine
from common.persona_roster import (
    ALL_PERSONAS,
    PERSONA_ROSTER,
    WAIFU_PERSONA_SPEC,
    detect_requested_persona,
    get_persona_spec,
    get_persona_voice_anchor,
    is_waifu_trigger,
    pick_anchor_persona,
)
from common.tts_engine import (
    CYBERCHAD_GTTS_FALLBACK_FILTER,
    WAIFU_CLEAN_FFMPEG_FILTER,
    clear_tts_cache,
    is_female_persona,
    resolve_gemini_tts_voice,
    synthesize_cyberchad_voice_with_meta,
)


@pytest.fixture(autouse=True)
def reset_state():
    tts_engine._edge_tts_cooldown_until = 0.0
    tts_engine._edge_female_tts_cooldown_until = 0.0
    clear_tts_cache()
    ai_manager._music_roast_user_times.clear()
    ai_manager._music_roast_seen_mg.clear()
    ai_manager._music_roast_mg_chunks.clear()
    ai_manager._music_roast_dedup_cache.clear()
    ai_manager._music_roast_in_flight_dedup.clear()
    ai_manager._ROAST_IN_FLIGHT.clear()
    yield
    tts_engine._edge_tts_cooldown_until = 0.0
    tts_engine._edge_female_tts_cooldown_until = 0.0
    clear_tts_cache()
    ai_manager._music_roast_user_times.clear()
    ai_manager._music_roast_seen_mg.clear()
    ai_manager._music_roast_mg_chunks.clear()
    ai_manager._music_roast_dedup_cache.clear()
    ai_manager._music_roast_in_flight_dedup.clear()
    ai_manager._ROAST_IN_FLIGHT.clear()


def _make_audio_msg(
    *,
    user_id: int = 7001,
    file_id: str = "waifu_fid_1",
    performer: str | None = "Artist",
    title: str | None = "Song",
    filename: str = "song.mp3",
    duration: int = 180,
    file_size: int = 1024,
) -> MagicMock:
    msg = MagicMock()
    msg.from_user = MagicMock(id=user_id, is_bot=False)
    msg.chat = MagicMock(id=user_id)
    msg.is_system_message = False
    msg.caption = None
    msg.media_group_id = None
    msg.message_id = 101
    msg.audio = MagicMock(
        file_id=file_id,
        performer=performer,
        title=title,
        file_name=filename,
        duration=duration,
        file_size=file_size,
        mime_type="audio/mpeg",
    )
    msg.document = None
    msg.reply = AsyncMock()
    msg.reply_voice = AsyncMock()
    return msg


def _make_bot(audio_bytes: bytes = b"MOCK_AUDIO_OK") -> AsyncMock:
    bot = AsyncMock()
    bot.get_file.return_value = MagicMock(file_path="music/t.mp3", file_size=len(audio_bytes))
    bot.download_file.return_value = io.BytesIO(audio_bytes)
    bot.send_message = AsyncMock()
    bot.send_voice = AsyncMock()
    return bot


class TestFemaleVoiceUnlock:
    def test_is_female_persona_strict_scoping(self):
        assert is_female_persona("waifu") is True
        assert is_female_persona("WAIFU") is True
        assert is_female_persona("cyberchad") is False
        assert is_female_persona("interrogator") is False
        assert is_female_persona("bunker_schizo") is False
        assert is_female_persona("night_doomer") is False
        assert is_female_persona("oldfag_2007") is False
        assert is_female_persona(None) is False
        assert is_female_persona("") is False

    def test_resolve_gemini_tts_voice_waifu_and_male_guard(self):
        assert resolve_gemini_tts_voice(persona_id="waifu") == "Aoede"
        assert resolve_gemini_tts_voice(persona_id="waifu", preset="studio_radio") == "Aoede"
        assert resolve_gemini_tts_voice(persona_id="waifu", voice_name="Leda") == "Leda"
        assert resolve_gemini_tts_voice(persona_id="waifu", voice_name="Kore") == "Kore"

        # Male personas strictly block female voices and stay on Charon
        assert resolve_gemini_tts_voice(persona_id="cyberchad") == "Charon"
        for blocked in ("Aoede", "Leda", "Kore", "ru-RU-SvetlanaNeural", "female"):
            assert resolve_gemini_tts_voice(persona_id="cyberchad", voice_name=blocked) == "Charon"

    @pytest.mark.asyncio
    async def test_waifu_edge_fallback_ru_and_en_no_pitch_down(self):
        with patch("common.tts_engine._should_try_gemini_tts", return_value=False), \
             patch("common.tts_engine._try_piper_synthesis", new_callable=AsyncMock) as mock_piper, \
             patch("edge_tts.Communicate") as mock_comm_cls, \
             patch("shutil.which", return_value="C:\\ffmpeg\\bin\\ffmpeg.exe"), \
             patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec, \
             patch("os.path.exists", return_value=True), \
             patch("os.path.getsize", return_value=4000), \
             patch("builtins.open", side_effect=lambda *a, **kw: io.BytesIO(b"MOCK_WAIFU_OGG")):
            mock_comm = AsyncMock()
            mock_comm.save = AsyncMock()
            mock_comm_cls.return_value = mock_comm

            mock_proc = AsyncMock()
            mock_proc.communicate.return_value = (b"", b"")
            mock_exec.return_value = mock_proc

            data_ru, _ = await synthesize_cyberchad_voice_with_meta(
                "Привет, интересный трек!", persona_id="waifu", allow_female_fallback=False
            )
            assert data_ru == b"MOCK_WAIFU_OGG"
            mock_piper.assert_not_called()
            assert mock_comm_cls.call_args_list[0][0][1] == "ru-RU-SvetlanaNeural"
            cmd_ru = mock_exec.call_args_list[0][0]
            assert WAIFU_CLEAN_FFMPEG_FILTER in cmd_ru
            assert CYBERCHAD_GTTS_FALLBACK_FILTER not in cmd_ru
            assert all("asetrate" not in str(arg) for arg in cmd_ru)

            data_en, _ = await synthesize_cyberchad_voice_with_meta(
                "Hey, this track sounds really sweet!", persona_id="waifu", allow_female_fallback=False
            )
            assert data_en == b"MOCK_WAIFU_OGG"
            assert mock_comm_cls.call_args_list[-1][0][1] == "en-US-AvaNeural"

    @pytest.mark.asyncio
    async def test_waifu_gtts_fallback_clean_while_male_blocked(self):
        with patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}), \
             patch("common.tts_engine._should_try_gemini_tts", return_value=False), \
             patch("common.tts_engine._try_piper_synthesis", new_callable=AsyncMock, return_value=None), \
             patch("common.tts_engine.asyncio.sleep", new_callable=AsyncMock), \
             patch("edge_tts.Communicate", side_effect=RuntimeError("Edge down")), \
             patch("gtts.gTTS") as mock_gtts_cls, \
             patch("shutil.which", return_value="C:\\ffmpeg\\bin\\ffmpeg.exe"), \
             patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec, \
             patch("os.path.exists", return_value=True), \
             patch("os.path.getsize", return_value=4000), \
             patch("builtins.open", MagicMock(return_value=io.BytesIO(b"MOCK_WAIFU_GTTS"))):
            mock_proc = AsyncMock()
            mock_proc.communicate.return_value = (b"", b"")
            mock_exec.return_value = mock_proc

            # Female persona allowed clean gTTS without masculine pitch-down
            res_w, _ = await synthesize_cyberchad_voice_with_meta(
                "Ну очень милый трек!", persona_id="waifu", allow_female_fallback=False
            )
            assert res_w == b"MOCK_WAIFU_GTTS"
            mock_gtts_cls.assert_called_once()
            cmd_w = mock_exec.call_args[0]
            assert WAIFU_CLEAN_FFMPEG_FILTER in cmd_w
            assert CYBERCHAD_GTTS_FALLBACK_FILTER not in cmd_w
            assert all("asetrate" not in str(arg) for arg in cmd_w)

            # Male persona strictly blocked when allow_female_fallback=False
            mock_gtts_cls.reset_mock()
            res_m, _ = await synthesize_cyberchad_voice_with_meta(
                "Тест блокировки для мужика.", persona_id="cyberchad", allow_female_fallback=False
            )
            assert res_m is None
            mock_gtts_cls.assert_not_called()


class TestWaifuPersonaRoster:
    def test_waifu_outside_aggressive_rotation_and_specs_intact(self):
        assert "waifu" not in PERSONA_ROSTER
        assert len(PERSONA_ROSTER) == 5
        assert sum(p.weight for p in PERSONA_ROSTER.values()) == 100
        assert "waifu" in ALL_PERSONAS
        assert WAIFU_PERSONA_SPEC.title == "Кибервайфу"
        assert WAIFU_PERSONA_SPEC.weight == 0
        assert get_persona_spec("waifu") is WAIFU_PERSONA_SPEC
        assert "Aoede" in get_persona_voice_anchor("waifu")
        assert len(WAIFU_PERSONA_SPEC.fallback_lines) >= 10

        for _ in range(200):
            assert pick_anchor_persona("b").persona_id != "waifu"

    @pytest.mark.parametrize("text", [
        "вайфу привет",
        "кибервайфу оцени трек",
        "кибер-вайфу скажи",
        "кибертян сюда",
        "waifu what do you think",
        "cyberwaifu help",
    ])
    def test_waifu_triggers_positive(self, text):
        assert is_waifu_trigger(text) is True
        assert detect_requested_persona(text) == "waifu"
        assert ai_manager.CYBERCHAD_NAME_REGEX.search(text) is not None

    @pytest.mark.parametrize("text", [
        "/waifu",
        "/вайфу",
        "https://cdn.waifu.im/sample.jpg",
        "обычный пост без вызова",
    ])
    def test_waifu_triggers_ignore_commands_and_urls(self, text):
        assert is_waifu_trigger(text) is False
        assert detect_requested_persona(text) is None

    def test_waifu_cast_prompt_is_warm_not_abusive(self):
        prompt = ai_manager._build_cast_system_prompt("waifu", is_direct=True)
        assert "Кибервайфу" in prompt
        assert "Aoede" in prompt
        assert "Злой матерный текст" not in prompt


class TestMusicMetaSanitizationAndModes:
    @pytest.mark.parametrize("raw,expected", [
        ("<unknown>", ""),
        ("unknown", ""),
        ("Unknown Artist", ""),
        ("неизвестный исполнитель", ""),
        ("none", ""),
        ("null", ""),
        ("``", ""),
        ("", ""),
        ("  Joy Division  ", "Joy Division"),
        ("Unknown Pleasures", "Unknown Pleasures"),
    ])
    def test_clean_music_meta_value(self, raw, expected):
        assert ai_manager._clean_music_meta_value(raw) == expected

    def test_format_music_track_label_and_extract_unknown(self):
        assert ai_manager._format_music_track_label("<unknown>", "Cool Track") == "Cool Track"
        assert ai_manager._format_music_track_label("``", "Cool Track") == "Cool Track"
        assert ai_manager._format_music_track_label("Неизвестный исполнитель", "Cool Track") == "Cool Track"
        assert ai_manager._format_music_track_label("Artist", "Track") == "Artist — Track"

        msg = _make_audio_msg(performer="<unknown>", title="Night Drive", filename="night_drive.mp3")
        meta = ai_manager.extract_music_metadata(msg)
        assert "<unknown>" not in meta["artist"].lower()
        assert ai_manager._format_music_track_label(meta["artist"], meta["title"]) == "Night Drive"

        prompt = ai_manager.build_single_music_roast_prompt(
            meta["artist"], meta["title"], meta["dur_str"], meta["filename"], {"title": "t"}
        )
        assert "<unknown>" not in prompt.split("не пиши <unknown>")[0]
        assert "Этот мерзкий" in prompt
        assert "Этот убогий" in prompt
        assert "Под этот убогий" in prompt

    def test_music_roast_mode_selection_and_distribution(self):
        with patch.object(ai_manager, "MUSIC_ROAST_MODE", "roast"):
            assert {ai_manager.pick_music_review_style() for _ in range(20)} == {("roast", "cyberchad")}
        with patch.object(ai_manager, "MUSIC_ROAST_MODE", "critic"):
            assert {ai_manager.pick_music_review_style() for _ in range(20)} == {("critic", "cyberchad")}
        with patch.object(ai_manager, "MUSIC_ROAST_MODE", "mixed"):
            rng_state = random.getstate()
            try:
                random.seed(42)
                picks = [ai_manager.pick_music_review_style() for _ in range(1000)]
            finally:
                random.setstate(rng_state)
            roast_n = sum(1 for s, p in picks if s == "roast" and p == "cyberchad")
            critic_n = sum(1 for s, p in picks if s == "critic" and p == "cyberchad")
            waifu_n = sum(1 for s, p in picks if s == "waifu" and p == "waifu")
            assert roast_n + critic_n + waifu_n == 1000
            assert 380 <= roast_n <= 520
            assert 290 <= critic_n <= 410
            assert 140 <= waifu_n <= 260

    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("ai_manager.MUSIC_ROAST_MODE", "mixed")
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=["fake-key"])
    @patch("ai_manager.httpx.AsyncClient")
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    @patch("common.database.add_music_roast", new_callable=AsyncMock)
    @patch("common.database.get_db", new_callable=AsyncMock)
    async def test_single_post_under_950_waifu_mode_and_clean_unknown(
        self, _db, _add, mock_proc, mock_synth, mock_httpx, _keys
    ):
        mock_synth.return_value = (b"WAIFU_AOEDE_OGG", None)
        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "candidates": [{
                    "content": {
                        "parts": [{
                            "text": (
                                "ВЕРДИКТ: Очень тёплая мелодия, я бы оставила её себе в ночной плейлист.\n"
                                "ОЦЕНКА: 8/10 💖 (уютная находка)"
                            )
                        }]
                    }
                }]
            },
        )
        mock_httpx.return_value.__aenter__.return_value = mock_client

        bot = _make_bot()
        msg = _make_audio_msg(user_id=7101, performer="<unknown>", title="Midnight Walk", filename="midnight.mp3")
        with patch("ai_manager.pick_music_review_style", return_value=("waifu", "waifu")):
            await ai_manager.handle_music_roast(bot, msg, board_id="b", stream="ru", post_num=500)

        assert mock_synth.call_args.kwargs["persona_id"] == "waifu"
        assert mock_proc.call_count == 1
        params = mock_proc.call_args[0][0]
        assert params.content["type"] == "voice"
        assert params.content["voice_bytes"] == b"WAIFU_AOEDE_OGG"
        assert params.content["persona_id"] == "waifu"
        assert params.content["is_cyberchad"] is False
        cap = params.content["caption"]
        assert "Midnight Walk" in cap
        assert "<unknown>" not in cap.lower()
        assert "``" not in cap
        assert "Кибервайфу" in cap
        assert "8/10 💖" in cap
        assert params.content["roast_text"]

    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("ai_manager.MUSIC_ROAST_MODE", "critic")
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=["fake-key"])
    @patch("ai_manager.httpx.AsyncClient")
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    @patch("common.database.add_music_roast", new_callable=AsyncMock)
    @patch("common.database.get_db", new_callable=AsyncMock)
    async def test_dual_posts_when_caption_exceeds_950_and_critic_keeps_positive_score(
        self, _db, _add, mock_proc, mock_synth, mock_httpx, _keys
    ):
        mock_synth.return_value = (b"CRITIC_OGG", None)
        long_review = "Отличная живая динамика и выразительный вокал, хотя середина чуть затянута. " * 16
        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "candidates": [{
                    "content": {
                        "parts": [{
                            "text": f"ВЕРДИКТ: {long_review}\nОЦЕНКА: 8/10 🎧 (сильный трек)"
                        }]
                    }
                }]
            },
        )
        mock_httpx.return_value.__aenter__.return_value = mock_client

        bot = _make_bot()
        msg = _make_audio_msg(user_id=7102, performer="Band", title="Anthem", filename="anthem.mp3")
        await ai_manager.handle_music_roast(bot, msg, board_id="b", stream="ru", post_num=501)

        assert mock_proc.call_count == 2
        p_text = mock_proc.call_args_list[0][0][0]
        p_voice = mock_proc.call_args_list[1][0][0]
        assert p_text.content["type"] == "text"
        assert len(p_text.content["text"]) > 950
        assert "Музразбор" in p_text.content["text"]
        assert "8/10 🎧" in p_text.content["text"]
        assert p_voice.content["type"] == "voice"
        assert p_voice.content["voice_bytes"] == b"CRITIC_OGG"
        assert mock_synth.call_args.kwargs["persona_id"] == "cyberchad"
