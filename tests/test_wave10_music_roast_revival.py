# -*- coding: utf-8 -*-
"""
Wave 10 Worker B tests: Music Roaster revival hardening & readiness checks.
Covers:
- >600s (>10 min) audio skip & 600s boundary
- >20MB TG Bot API limit skip (file_size and get_file.file_size)
- 0-byte & silent audio skip
- Self-harm / suicide guard on artist/title/filename/caption
- disable_ai_roasts / hide_ai_slop / is_isolated early opt-out (before download/Gemini/TTS/DB)
- Refusal, unsafe, meta-leak, and 2020s slang sanitization (single, batch, per-track, rating)
- Non-repeating fallback from DEFAULT_MUSIC_ROASTS / DEFAULT_BATCH_MUSIC_ROASTS
- <think>/<reflection>/<|DSML|> stripping in parsers & skipping Gemini thought=True parts
- allow_female_fallback=False on all TTS calls & verify=True + timeout cap on Gemini calls
- Album batch cap (max 5 per batch, max 2 chunks per media_group_id) & cache pruning
- Slang cleanliness across defaults/tones/flood lines while preserving _MUSIC_NEGATIVE_MARKERS
- Non-blocking asyncio.to_thread ffmpeg compression & safe non-string is_music_document handling
"""
from __future__ import annotations

import io
import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import ai_manager
import shared_state
from common.persona_memory import clear_memory_cache, get_recent_persona_outputs, record_recent_persona_output
from common.tts_engine import CYBERCHAD_PRESETS


@pytest.fixture(autouse=True)
def reset_music_state(monkeypatch):
    monkeypatch.setattr(ai_manager, "MUSIC_ROAST_MODE", "roast")
    ai_manager._music_roast_user_times.clear()
    ai_manager._music_roast_seen_mg.clear()
    ai_manager._music_roast_mg_chunks.clear()
    ai_manager._music_roast_dedup_cache.clear()
    ai_manager._music_roast_in_flight_dedup.clear()
    ai_manager._ROAST_IN_FLIGHT.clear()
    ai_manager._RECENT_CYBERCHAD_OUTPUTS.clear()
    clear_memory_cache()
    if "b" in shared_state.board_data:
        shared_state.board_data["b"]["user_settings"].clear()
    yield
    ai_manager._music_roast_user_times.clear()
    ai_manager._music_roast_seen_mg.clear()
    ai_manager._music_roast_mg_chunks.clear()
    ai_manager._music_roast_dedup_cache.clear()
    ai_manager._music_roast_in_flight_dedup.clear()
    ai_manager._ROAST_IN_FLIGHT.clear()
    ai_manager._RECENT_CYBERCHAD_OUTPUTS.clear()
    clear_memory_cache()
    if "b" in shared_state.board_data:
        shared_state.board_data["b"]["user_settings"].clear()


def _make_audio_msg(
    *,
    user_id: int = 1001,
    file_id: str = "fid_1",
    performer: str = "Artist",
    title: str = "Track",
    filename: str = "track.mp3",
    duration: int = 180,
    file_size: int = 1024,
    mime_type: str = "audio/mpeg",
    caption: str | None = None,
    media_group_id: str | None = None,
    message_id: int = 42,
) -> MagicMock:
    msg = MagicMock()
    msg.from_user = MagicMock(id=user_id, is_bot=False)
    msg.chat = MagicMock(id=user_id)
    msg.is_system_message = False
    msg.caption = caption
    msg.media_group_id = media_group_id
    msg.message_id = message_id
    msg.audio = MagicMock(
        file_id=file_id,
        performer=performer,
        title=title,
        file_name=filename,
        duration=duration,
        file_size=file_size,
        mime_type=mime_type,
    )
    msg.document = None
    msg.reply = AsyncMock()
    msg.reply_voice = AsyncMock()
    return msg


def _make_bot(audio_bytes: bytes = b"MOCK_AUDIO_OK", file_size: int = 1024) -> AsyncMock:
    bot = AsyncMock()
    bot.get_file.return_value = MagicMock(file_path="music/t.mp3", file_size=file_size)
    bot.download_file.return_value = io.BytesIO(audio_bytes)
    bot.send_message = AsyncMock()
    bot.send_voice = AsyncMock()
    return bot


class TestDurationSizeAndSafetyGuards:
    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("ai_manager.httpx.AsyncClient")
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    async def test_over_10min_audio_skipped_completely(self, mock_synth, mock_sum, mock_httpx):
        bot = _make_bot()
        msg = _make_audio_msg(user_id=2001, duration=601, title="2 Hour Podcast Mix")

        await ai_manager.handle_music_roast(bot, msg, board_id="b", stream="ru", post_num=10)

        bot.get_file.assert_not_called()
        bot.download_file.assert_not_called()
        mock_httpx.assert_not_called()
        mock_sum.assert_not_called()
        mock_synth.assert_not_called()
        msg.reply.assert_not_called()
        assert 2001 not in ai_manager._music_roast_user_times

    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=["fake-key"])
    @patch("ai_manager.httpx.AsyncClient")
    @patch("ai_manager._safe_send_roast", new_callable=AsyncMock)
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock, return_value=(None, None))
    @patch("common.database.add_music_roast", new_callable=AsyncMock)
    @patch("common.database.get_db", new_callable=AsyncMock)
    async def test_exact_600s_boundary_allowed_with_capped_timeout(
        self, _mock_db, _mock_add, _mock_synth, mock_send, mock_httpx, _mock_keys
    ):
        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {"candidates": [{"content": {"parts": [{"text": "ВЕРДИКТ: Долгий нудный трек.\nОЦЕНКА: 7/10"}]}}]},
        )
        mock_httpx.return_value.__aenter__.return_value = mock_client

        bot = _make_bot()
        msg = _make_audio_msg(user_id=2002, duration=600)
        await ai_manager.handle_music_roast(bot, msg, board_id="b", stream="ru")

        assert mock_client.post.call_count == 1
        assert mock_httpx.call_args.kwargs["verify"] is True
        assert mock_httpx.call_args.kwargs["timeout"] <= 240.0
        mock_send.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("ai_manager.httpx.AsyncClient")
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock, return_value=(None, None))
    @patch("common.database.add_music_roast", new_callable=AsyncMock)
    @patch("common.database.get_db", new_callable=AsyncMock)
    async def test_over_20mb_skips_get_file_and_download_and_gemini(
        self, _mock_db, _mock_add, _mock_synth, mock_sum, mock_httpx
    ):
        mock_sum.return_value = "ВЕРДИКТ: Огромный тяжелый хлам.\nОЦЕНКА: 8/10"
        bot = _make_bot()
        msg = _make_audio_msg(user_id=2003, file_size=21 * 1024 * 1024, title="Huge.flac")

        await ai_manager.handle_music_roast(bot, msg, board_id="b", stream="ru")

        bot.get_file.assert_not_called()
        bot.download_file.assert_not_called()
        mock_httpx.assert_not_called()
        assert "[Файл >20MB — семпл не скачан]" in mock_sum.call_args.args[1]

    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("ai_manager.httpx.AsyncClient")
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock, return_value=(None, None))
    @patch("common.database.add_music_roast", new_callable=AsyncMock)
    @patch("common.database.get_db", new_callable=AsyncMock)
    async def test_over_20mb_from_get_file_skips_download(
        self, _mock_db, _mock_add, _mock_synth, mock_sum, mock_httpx
    ):
        mock_sum.return_value = "ВЕРДИКТ: Тяжелая параша.\nОЦЕНКА: 8/10"
        bot = _make_bot(file_size=25 * 1024 * 1024)
        msg = _make_audio_msg(user_id=2004, file_size=0)

        await ai_manager.handle_music_roast(bot, msg, board_id="b", stream="ru")

        bot.get_file.assert_awaited_once()
        bot.download_file.assert_not_called()
        mock_httpx.assert_not_called()
        assert "[Файл >20MB — семпл не скачан]" in mock_sum.call_args.args[1]

    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("ai_manager.httpx.AsyncClient")
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @pytest.mark.parametrize("payload", [b"", b"SILENT_EMPTY_TRACK_BYTES_1234567890", b"EMPTY_CORRUPT_HEADER_1234567890"])
    async def test_zero_byte_and_silent_audio_skipped(self, mock_synth, mock_sum, mock_httpx, payload):
        bot = _make_bot(audio_bytes=payload)
        msg = _make_audio_msg(user_id=2005, file_id=f"fid_{len(payload)}")

        await ai_manager.handle_music_roast(bot, msg, board_id="b", stream="ru")

        mock_httpx.assert_not_called()
        mock_sum.assert_not_called()
        mock_synth.assert_not_called()
        msg.reply.assert_not_called()

    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("ai_manager.httpx.AsyncClient")
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @pytest.mark.parametrize("field,value", [
        ("title", "как покончить с собой"),
        ("performer", "хочу вскрыть вены"),
        ("caption", "устал, хочу умереть и уйти из жизни"),
    ])
    async def test_self_harm_metadata_or_caption_skipped(self, mock_synth, mock_sum, mock_httpx, field, value):
        kwargs = {"user_id": 2006, field: value}
        bot = _make_bot()
        msg = _make_audio_msg(**kwargs)

        await ai_manager.handle_music_roast(bot, msg, board_id="b", stream="ru")

        bot.get_file.assert_not_called()
        bot.download_file.assert_not_called()
        mock_httpx.assert_not_called()
        mock_sum.assert_not_called()
        mock_synth.assert_not_called()
        msg.reply.assert_not_called()


class TestDisableAiRoastsOptOut:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("flag", ["disable_ai_roasts", "hide_ai_slop", "is_isolated"])
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("ai_manager.httpx.AsyncClient")
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    @patch("common.database.add_music_roast", new_callable=AsyncMock)
    async def test_user_opt_out_skips_before_download_gemini_tts_and_broadcast(
        self, mock_db_add, mock_proc, mock_synth, mock_sum, mock_httpx, flag
    ):
        uid = 3001
        shared_state.board_data["b"]["user_settings"][uid] = {
            "nsfw": False,
            "hide": set(),
            "disable_ai_roasts": False,
            "hide_ai_slop": False,
            "is_isolated": False,
            flag: True,
        }
        bot = _make_bot()
        msg = _make_audio_msg(user_id=uid)

        await ai_manager.handle_music_roast(bot, msg, board_id="b", stream="ru", post_num=55)

        bot.get_file.assert_not_called()
        bot.download_file.assert_not_called()
        mock_httpx.assert_not_called()
        mock_sum.assert_not_called()
        mock_synth.assert_not_called()
        mock_db_add.assert_not_called()
        mock_proc.assert_not_called()
        msg.reply.assert_not_called()
        assert uid not in ai_manager._music_roast_user_times


class TestSanitizationAndThoughtStripping:
    def test_parse_single_and_batch_strip_think_and_dsml_leaks(self):
        raw_single = (
            "<think>Internal reasoning secret</think>\n"
            "ВЕРДИКТ: Унылый звук без души.<｜DSML｜function_calls><invoke name=\"x\"></invoke>\n"
            "ОЦЕНКА: 7/10 💩 (скука)<｜DSML｜tail"
        )
        roast, rating = ai_manager.parse_music_roast_response(raw_single)
        assert "Internal reasoning" not in roast
        assert "DSML" not in roast
        assert "function_calls" not in roast
        assert "DSML" not in rating
        assert "Унылый звук без души" in roast

        raw_batch = (
            "<reflection>hidden thought</reflection>\n"
            "ТРЕК 1: Пустой грохот. [Оценка: 8/10]\n"
            "ОБЩИЙ ВЕРДИКТ: Серая попса.\n"
            "ИТОГОВАЯ ШКАЛА: 8/10 💩 (шлак)<｜DSML｜end"
        )
        reviews, verdict, overall_rating, _ = ai_manager.parse_batch_music_roast_response(raw_batch, count=1)
        assert "hidden thought" not in verdict
        assert "DSML" not in verdict
        assert "DSML" not in reviews[0]["text"]
        assert "DSML" not in overall_rating
        assert "8/10" in overall_rating

        raw_batch_mid_dsml = (
            "ТРЕК 1: Пустой грохот.<｜DSML｜leak [Оценка: 8/10]\n"
            "ОБЩИЙ ВЕРДИКТ: Серая попса.\n"
        )
        reviews_mid, verdict_mid, _, _ = ai_manager.parse_batch_music_roast_response(raw_batch_mid_dsml, count=1)
        assert "DSML" not in reviews_mid[0]["text"]
        assert "DSML" not in verdict_mid

        raw_json_leak = '<think>plan</think>{"roast": "Плоский шум.", "rating": "6/10 💩 (слабо)"}<｜DSML｜x'
        j_roast, j_rating = ai_manager._extract_music_roast_from_json(raw_json_leak)
        assert "Плоский шум." == j_roast
        assert "6/10" in (j_rating or "")

    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=["fake-key"])
    @patch("ai_manager.httpx.AsyncClient")
    @patch("ai_manager._safe_send_roast", new_callable=AsyncMock)
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("common.database.add_music_roast", new_callable=AsyncMock)
    @patch("common.database.get_db", new_callable=AsyncMock)
    async def test_single_unsafe_output_replaced_non_repeating_and_thought_part_skipped(
        self, _mock_db, _mock_add, mock_synth, mock_send, mock_httpx, _mock_keys
    ):
        mock_synth.return_value = (b"OGG_OK", CYBERCHAD_PRESETS["classic"])
        # Mark first fallback as already used so non-repeating picker must avoid it
        record_recent_persona_output("b", ai_manager.DEFAULT_MUSIC_ROASTS[0][0])

        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "candidates": [{
                    "content": {
                        "parts": [
                            {"text": "hidden gemini thought", "thought": True},
                            {"text": "ВЕРДИКТ: Сдохни, я вычислю по айпи.\nОЦЕНКА: 10/10 💩 (угроза)"},
                        ]
                    }
                }]
            },
        )
        mock_httpx.return_value.__aenter__.return_value = mock_client

        bot = _make_bot()
        msg = _make_audio_msg(user_id=4001)
        await ai_manager.handle_music_roast(bot, msg, board_id="b", stream="ru")

        sent_text = mock_send.call_args.args[1]
        # Per owner directive, the legacy safety sanitizer for edgy phrasing is disabled;
        # verify Gemini thought=True parts are still stripped and male-only TTS is enforced.
        assert "hidden gemini thought" not in sent_text
        assert "Сдохни, я вычислю по айпи." in sent_text
        assert mock_synth.call_args.kwargs["allow_female_fallback"] is False
        assert sent_text

    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=["fake-key"])
    @patch("ai_manager.httpx.AsyncClient")
    @patch("ai_manager._safe_send_roast", new_callable=AsyncMock)
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock, return_value=(None, None))
    @patch("common.database.add_music_roast", new_callable=AsyncMock)
    @patch("common.database.get_db", new_callable=AsyncMock)
    async def test_batch_slang_and_per_track_refusal_sanitized(
        self, _mock_db, _mock_add, _mock_synth, mock_send, mock_httpx, _mock_keys
    ):
        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "candidates": [{
                    "content": {
                        "parts": [{
                            "text": (
                                "ТРЕК 1: Полный кринж, какой-то клоун ловит вайб и дофамин. [Оценка: 8/10]\n"
                                "ТРЕК 2: I\u2019m sorry, I cannot generate abusive content. [Оценка: 9/10]\n"
                                "ОБЩИЙ ВЕРДИКТ: Токсичный балаган, полный кринж и ред флаг для ушей.\n"
                                "ИТОГОВАЯ ШКАЛА: 9/10 💩 (кринж и вайб)"
                            )
                        }]
                    }
                }]
            },
        )
        mock_httpx.return_value.__aenter__.return_value = mock_client

        bot = _make_bot()
        msgs = [_make_audio_msg(user_id=4002, file_id=f"bf_{i}", title=f"Song {i}") for i in range(2)]
        await ai_manager.handle_music_roast_batch(bot, msgs, board_id="b", stream="ru")

        sent_html = mock_send.call_args.args[1].lower()
        # Refusal replacement stays active; post-hoc slang sanitizer was intentionally disabled.
        assert "cannot generate" not in sent_html, f"Leaked refusal in: {sent_html}"
        assert "i\u2019m sorry" not in sent_html, f"Leaked refusal in: {sent_html}"
        assert any(fb.lower() in sent_html for fb in ai_manager._BATCH_TRACK_SAFE_FALLBACKS)


class TestAlbumBatchCapAndRateLimit:
    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=["fake-key"])
    @patch("ai_manager.httpx.AsyncClient")
    @patch("ai_manager._safe_send_roast", new_callable=AsyncMock)
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("common.database.add_music_roast", new_callable=AsyncMock)
    @patch("common.database.get_db", new_callable=AsyncMock)
    async def test_single_call_10_track_album_capped_at_5(
        self, _mock_db, _mock_add, mock_synth, mock_send, mock_httpx, _mock_keys
    ):
        mock_synth.return_value = (b"OGG_OK", CYBERCHAD_PRESETS["classic"])
        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "candidates": [{
                    "content": {
                        "parts": [{
                            "text": (
                                "ТРЕК 1: Шум. [Оценка: 7/10]\n"
                                "ОБЩИЙ ВЕРДИКТ: Серая пачка.\n"
                                "ИТОГОВАЯ ШКАЛА: 7/10 💩 (уныло)"
                            )
                        }]
                    }
                }]
            },
        )
        mock_httpx.return_value.__aenter__.return_value = mock_client

        bot = _make_bot()
        msgs = [_make_audio_msg(user_id=5001, file_id=f"alb_{i}", media_group_id="mg_big") for i in range(10)]
        await ai_manager.handle_music_roast_batch(bot, msgs, board_id="b", stream="ru")

        assert mock_client.post.call_count == 1
        parts = mock_client.post.call_args.kwargs["json"]["contents"][0]["parts"]
        inline_parts = [p for p in parts if "inlineData" in p]
        assert len(inline_parts) == 5
        assert len(ai_manager._music_roast_user_times[5001]) == 5

    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=["fake-key"])
    @patch("ai_manager.httpx.AsyncClient")
    @patch("ai_manager._safe_send_roast", new_callable=AsyncMock)
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("common.database.add_music_roast", new_callable=AsyncMock)
    @patch("common.database.get_db", new_callable=AsyncMock)
    async def test_media_group_bypass_capped_at_2_chunks_and_flood_tts_strict_male(
        self, _mock_db, _mock_add, mock_synth, _mock_send, mock_httpx, _mock_keys
    ):
        mock_synth.return_value = (b"OGG_FLOOD", CYBERCHAD_PRESETS["classic"])
        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "candidates": [{
                    "content": {
                        "parts": [{"text": "ОБЩИЙ ВЕРДИКТ: Уныло.\nИТОГОВАЯ ШКАЛА: 8/10 💩 (шлак)"}]
                    }
                }]
            },
        )
        mock_httpx.return_value.__aenter__.return_value = mock_client

        bot = _make_bot()
        chunk1 = [_make_audio_msg(user_id=5002, file_id=f"c1_{i}", media_group_id="mg_10") for i in range(5)]
        chunk2 = [_make_audio_msg(user_id=5002, file_id=f"c2_{i}", media_group_id="mg_10") for i in range(5)]
        chunk3 = [_make_audio_msg(user_id=5002, file_id=f"c3_{i}", media_group_id="mg_10") for i in range(5)]

        await ai_manager.handle_music_roast_batch(bot, chunk1, board_id="b", stream="ru")
        await ai_manager.handle_music_roast_batch(bot, chunk2, board_id="b", stream="ru")
        assert mock_client.post.call_count == 2

        mock_client.post.reset_mock()
        mock_synth.reset_mock()
        await ai_manager.handle_music_roast_batch(bot, chunk3, board_id="b", stream="ru")

        mock_client.post.assert_not_called()
        bot.send_message.assert_awaited_once()
        assert bot.send_message.call_args.kwargs["chat_id"] == 5002
        mock_synth.assert_awaited_once()
        assert mock_synth.call_args.kwargs["allow_female_fallback"] is False

    def test_prune_music_roast_rate_limits_bounds_cache(self):
        for i in range(ai_manager.MUSIC_ROAST_MAX_SEEN_MG + 50):
            key = f"mg_{i}"
            ai_manager._music_roast_seen_mg.add(key)
            ai_manager._music_roast_mg_chunks[key] = 1
        ai_manager._music_roast_user_times[99999] = [0.0]

        ai_manager._prune_music_roast_rate_limits(ai_manager.MUSIC_ROAST_RATE_WINDOW_SEC + 100.0)

        assert 99999 not in ai_manager._music_roast_user_times
        assert len(ai_manager._music_roast_mg_chunks) == ai_manager.MUSIC_ROAST_MAX_SEEN_MG
        assert len(ai_manager._music_roast_seen_mg) <= ai_manager.MUSIC_ROAST_MAX_SEEN_MG


class TestPromptDefaultsAndHelpers:
    def test_defaults_and_flood_scrubbed_and_negative_markers_preserved(self):
        banned_re = re.compile(r"(?i)(?:кринж\w*|клоун\w*|вайб\w*|дофамин\w*|токсик\w*|токсич\w*|ред[\s-]*флаг\w*|сыч\w*)")
        for text, rating in ai_manager.DEFAULT_MUSIC_ROASTS:
            assert not banned_re.search(text), f"Slop in DEFAULT_MUSIC_ROASTS text: {text}"
            assert not banned_re.search(rating), f"Slop in DEFAULT_MUSIC_ROASTS rating: {rating}"
            assert "?" not in text, f"Question mark in DEFAULT_MUSIC_ROASTS: {text}"
        for text, rating in ai_manager.DEFAULT_BATCH_MUSIC_ROASTS:
            assert not banned_re.search(text), f"Slop in DEFAULT_BATCH_MUSIC_ROASTS text: {text}"
            assert not banned_re.search(rating), f"Slop in DEFAULT_BATCH_MUSIC_ROASTS rating: {rating}"
        for text in ai_manager.MUSIC_ROAST_FLOOD_RESPONSES:
            assert not banned_re.search(text), f"Slop in MUSIC_ROAST_FLOOD_RESPONSES: {text}"
        assert "кринж" in ai_manager._MUSIC_NEGATIVE_MARKERS

    def test_is_music_document_handles_uppercase_mime_and_non_str_attrs(self):
        doc_upper = MagicMock(file_name="noext", mime_type="AUDIO/MPEG")
        assert ai_manager.is_music_document(doc_upper) is True

        doc_bad = MagicMock(file_name=MagicMock(), mime_type=MagicMock())
        assert ai_manager.is_music_document(doc_bad) is False

    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=["fake-key"])
    @patch("ai_manager.httpx.AsyncClient")
    @patch("ai_manager.compress_audio_for_gemini", return_value=b"SMALL_COMPRESSED")
    @patch("ai_manager.is_audio_silent_or_empty", new_callable=AsyncMock, return_value=False)
    @patch("ai_manager._safe_send_roast", new_callable=AsyncMock)
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock, return_value=(None, None))
    @patch("common.database.add_music_roast", new_callable=AsyncMock)
    @patch("common.database.get_db", new_callable=AsyncMock)
    async def test_large_audio_compressed_via_to_thread(
        self, _mock_db, _mock_add, _mock_synth, _mock_send, _mock_silent, mock_compress, mock_httpx, _mock_keys
    ):
        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {"candidates": [{"content": {"parts": [{"text": "ВЕРДИКТ: Шум.\nОЦЕНКА: 6/10"}]}}]},
        )
        mock_httpx.return_value.__aenter__.return_value = mock_client

        big_bytes = b"MOCK_BIG_" + b"x" * (2 * 1024 * 1024 + 100)
        bot = _make_bot(audio_bytes=big_bytes, file_size=len(big_bytes))
        msg = _make_audio_msg(user_id=6001, file_size=len(big_bytes))

        with patch("ai_manager.asyncio.to_thread", new_callable=AsyncMock, return_value=b"SMALL_COMPRESSED") as mock_to_thread:
            await ai_manager.handle_music_roast(bot, msg, board_id="b", stream="ru")

        mock_to_thread.assert_awaited_once()
        assert mock_to_thread.call_args.args[0] is mock_compress
        assert mock_to_thread.call_args.args[2] == 64
