# -*- coding: utf-8 -*-
"""
Regression tests for:
1. System post headers must suppress random human prefixes/circles when is_system=True
   (including auction_engine.dispatch_auction_completion_notifications), while normal
   human posts calling format_header(..., is_system=False) with default author_id=0
   MUST keep random prefixes unchanged.
2. Music review (#636949) rating_text truncation/parenthesis balancing, JSON comma
   preservation, wrapped rating continuation lines, and non-roast preset selection/logging.
"""
from __future__ import annotations

import io
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import ai_manager
import auction_engine
from post_helpers import format_header


class TestSystemVsHumanHeaders:
    @pytest.mark.asyncio
    async def test_system_header_never_gets_random_prefix_while_human_keeps_it(self, isolated_test_db):
        import shared_state

        had_b = "b" in shared_state.board_data
        saved_b = shared_state.board_data.get("b")
        try:
            for rand_val in (0.001, 0.017, 0.105, 0.143, 0.169, 0.185):
                with patch("random.random", return_value=rand_val):
                    sys_hdr = await format_header("b", 636673, author_id=0, stream="ru", is_system=True)
                    assert sys_hdr.endswith("Пост №636673")
                    for forbidden in ("Анонимус - ", "Нариман Намазов - ", "Куколд - ", "Ариец - ", "### АДМИН ###"):
                        assert forbidden not in sys_hdr

            # Human default path (e.g. delivery_manager site posts / legacy tests) MUST stay untouched
            with patch("random.random", return_value=0.169):
                human_hdr = await format_header("b", 12345, author_id=0, stream="ru")
                assert "Ариец - " in human_hdr
                assert "Пост №12345" in human_hdr
        finally:
            if had_b:
                shared_state.board_data["b"] = saved_b
            else:
                shared_state.board_data.pop("b", None)

    @pytest.mark.asyncio
    async def test_auction_completion_announcement_uses_is_system_true(self):
        import shared_state

        had_b = "b" in shared_state.board_data
        saved_b = shared_state.board_data.get("b")
        fake_bot = AsyncMock()
        captured = {}

        async def fake_update_post_content(pnum, content):
            captured["pnum"] = pnum
            captured["content"] = dict(content)

        finished = [{
            "auction_id": 3,
            "lot_type": "board_pin",
            "title": "Закреп треда в /b/",
            "description": "Ваучер на 24ч",
            "winning_bid": 25000.0,
            "winner_id": 555001,
            "winner_name": "Анон [abc123]",
            "board_id": "b",
        }]

        try:
            with (
                patch("random.random", return_value=0.105),
                patch("common.database.create_post", new_callable=AsyncMock, return_value=637900),
                patch("common.database.update_post_content", new_callable=AsyncMock, side_effect=fake_update_post_content),
                patch("shared_state.enqueue_board_message", new_callable=AsyncMock),
                patch("post_helpers.format_header", wraps=format_header) as spy_hdr,
            ):
                stats = await auction_engine.dispatch_auction_completion_notifications(
                    fake_bot, finished, board_data={"b": {"users": {"active": {1}, "banned": set()}}}
                )
        finally:
            if had_b:
                shared_state.board_data["b"] = saved_b
            else:
                shared_state.board_data.pop("b", None)

        assert stats["board_posts"] == 1
        spy_hdr.assert_awaited_once_with("b", 637900, author_id=0, is_system=True)
        hdr = captured["content"]["header"]
        assert hdr.startswith("### ABU YACHT AUCTION ###\n")
        assert "Анонимус - " not in hdr
        assert hdr.endswith("Пост №637900")


class TestMusicReviewRatingAndPreset:
    def test_format_rating_balances_unclosed_paren_and_keeps_valid_text(self):
        # Exact real #636949 truncated rating case
        fixed_waifu = ai_manager.format_music_style_rating(
            "7/10 💖 (забавно и залипательно, утащу", style="waifu"
        )
        assert fixed_waifu == "7/10 💖 (забавно и залипательно, утащу)"
        assert fixed_waifu.count("(") == fixed_waifu.count(")")

        fixed_empty_paren = ai_manager.format_music_style_rating("8/10 💖 (", style="waifu")
        assert fixed_empty_paren == "8/10 💖"

        fixed_roast = ai_manager.format_music_rating_display("9/10 💩 (ушной понос,")
        assert fixed_roast == "9/10 💩 (ушной понос)"
        assert fixed_roast.count("(") == fixed_roast.count(")")

    def test_truncate_rating_text_never_cuts_mid_word_or_mid_paren(self):
        long_rating = "8/10 💖 (" + " ".join(["залипательный"] * 22) + ")"
        trimmed = ai_manager._truncate_rating_text(long_rating, max_len=200)
        assert len(trimmed) <= 200
        assert trimmed.count("(") == trimmed.count(")")
        assert trimmed.endswith("залипательный)")

        # Short string under 200 chars is never chopped at 100 chars
        mid_rating = "7/10 💖 (" + "очень милая ночная мелодия " * 4 + "утащу себе)"
        assert 100 < len(mid_rating) <= 200
        assert ai_manager._truncate_rating_text(mid_rating, max_len=200) == mid_rating

    def test_json_extractor_preserves_comma_inside_quoted_rating(self):
        raw = '{"verdict": "Очень милый трек для прогулки ночью.", "rating": "7/10 💖 (забавно и залипательно, утащу себе в плейлист)"}'
        v, r = ai_manager.parse_music_review_response(raw, style="waifu")
        assert "Очень милый трек" in v
        assert r == "7/10 💖 (забавно и залипательно, утащу себе в плейлист)"

    def test_parse_music_review_joins_wrapped_rating_line(self):
        raw = (
            "ВЕРДИКТ: Забавный и бодрый трек на вечер.\n"
            "ОЦЕНКА: 7/10 💖 (забавно и залипательно, утащу\n"
            "себе в плейлист)"
        )
        v, r = ai_manager.parse_music_review_response(raw, style="waifu")
        assert "Забавный и бодрый трек" in v
        assert r == "7/10 💖 (забавно и залипательно, утащу себе в плейлист)"

    @pytest.mark.asyncio
    async def test_waifu_mode_does_not_pick_or_log_roast_preset_and_saves_balanced_rating(self, caplog):
        long_waifu_rating = "7/10 💖 (" + " ".join(["мило"] * 30)
        bot = AsyncMock()
        bot.get_file.return_value = MagicMock(file_path="music/w.mp3", file_size=1024)
        bot.download_file.return_value = io.BytesIO(b"MOCK_AUDIO_OK")
        msg = MagicMock()
        msg.from_user = MagicMock(id=990101, is_bot=False)
        msg.chat = MagicMock(id=990101)
        msg.is_system_message = False
        msg.caption = None
        msg.media_group_id = None
        msg.message_id = 77
        msg.audio = MagicMock(
            file_id="waifu_preset_fid_1",
            file_unique_id="waifu_preset_uid_1",
            performer="Artist",
            title="Track",
            file_name="track.mp3",
            duration=120,
            file_size=1024,
            mime_type="audio/mpeg",
        )
        msg.document = None
        msg.reply = AsyncMock()

        saved_calls = []

        async def fake_add_music_roast(*args, **kwargs):
            saved_calls.append(kwargs)

        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "candidates": [{
                    "finishReason": "STOP",
                    "content": {"parts": [{"text": f"ВЕРДИКТ: Очень мило.\nОЦЕНКА: {long_waifu_rating}"}]},
                }]
            },
        )

        with (
            caplog.at_level(logging.INFO, logger="ai_manager"),
            patch("ai_manager.MUSIC_ROASTS_ENABLED", True),
            patch("ai_manager.pick_music_review_style", return_value=("waifu", "waifu")),
            patch("ai_manager.get_music_roast_preset") as mock_roast_preset,
            patch("common.token_pool.google_pool.get_all_active_tokens", return_value=["fake-key"]),
            patch("ai_manager.httpx.AsyncClient") as mock_httpx,
            patch("summarize.get_shared_http_client", return_value=mock_client),
            patch("ai_manager._safe_send_roast", new_callable=AsyncMock),
            patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock, return_value=(None, None)),
            patch("common.database.add_music_roast", new_callable=AsyncMock, side_effect=fake_add_music_roast),
            patch("common.database.get_db", new_callable=AsyncMock),
        ):
            mock_httpx.return_value.__aenter__.return_value = mock_client
            await ai_manager.handle_music_roast_batch(bot, [msg], board_id="b", stream="ru", post_num=636949)

        mock_roast_preset.assert_not_called()
        roast_titles = [v["title"] for v in ai_manager.MUSIC_ROAST_TONES.values()]
        for rt in roast_titles:
            assert rt not in caplog.text
        assert "Кибервайфу" in caplog.text
        assert len(saved_calls) == 1
        saved_rating = saved_calls[0]["rating_text"]
        assert saved_rating.count("(") == saved_rating.count(")")
        assert 100 < len(saved_rating) <= 200
        assert saved_rating.endswith("мило)")

    @pytest.mark.asyncio
    async def test_batch_waifu_fallback_prompt_excludes_roast_preset_title(self):
        captured_prompts = []

        async def fake_sum(sys_prompt, user_msg, **kwargs):
            captured_prompts.append(user_msg)
            return "ТРЕК 1: Мило [Оценка: 7/10]\nТРЕК 2: Классно [Оценка: 8/10]\nОБЩИЙ ВЕРДИКТ: Уютно.\nИТОГОВАЯ ОЦЕНКА: 8/10 💖 (нравится)"

        bot = AsyncMock()
        bot.get_file.return_value = MagicMock(file_path="music/w.mp3", file_size=1024)
        bot.download_file.return_value = io.BytesIO(b"MOCK_AUDIO_OK")
        msgs = []
        for idx in (1, 2):
            m = MagicMock()
            m.from_user = MagicMock(id=990202, is_bot=False)
            m.chat = MagicMock(id=990202)
            m.is_system_message = False
            m.caption = None
            m.media_group_id = "mg_waifu_test"
            m.message_id = 100 + idx
            m.audio = MagicMock(
                file_id=f"waifu_batch_fid_{idx}",
                file_unique_id=f"waifu_batch_uid_{idx}",
                performer="Artist",
                title=f"Track {idx}",
                file_name=f"track_{idx}.mp3",
                duration=120,
                file_size=1024,
                mime_type="audio/mpeg",
            )
            m.document = None
            m.reply = AsyncMock()
            msgs.append(m)

        with (
            patch("ai_manager.MUSIC_ROASTS_ENABLED", True),
            patch("ai_manager.pick_music_review_style", return_value=("waifu", "waifu")),
            patch("ai_manager.get_music_roast_preset") as mock_roast_preset,
            patch("common.token_pool.google_pool.get_all_active_tokens", return_value=[]),
            patch("common.token_pool.google_pool.tokens", []),
            patch("summarize._load_google_keys", return_value=[]),
            patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock, side_effect=fake_sum),
            patch("ai_manager._safe_send_roast", new_callable=AsyncMock),
            patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock, return_value=(None, None)),
            patch("common.database.add_music_roast", new_callable=AsyncMock),
            patch("common.database.get_db", new_callable=AsyncMock),
        ):
            await ai_manager.handle_music_roast_batch(bot, msgs, board_id="b", stream="ru", post_num=636950)

        mock_roast_preset.assert_not_called()
        assert len(captured_prompts) == 1
        assert "как Кибервайфу" in captured_prompts[0]
        for rt in [v["title"] for v in ai_manager.MUSIC_ROAST_TONES.values()]:
            assert rt not in captured_prompts[0]
