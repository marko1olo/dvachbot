# -*- coding: utf-8 -*-
"""
Regression tests for:
1. is_isolated=1 masking across Cyberchad/Anchor/Interrogator context builders & post-generation scrub.
2. Removal of "Шеф" sycophancy & equal treatment of amulet holders.
3. MR#1686/1687 batch music splitter (Cyrillic/Latin homoglyphs, inline markers, markdown wrappers).
4. NY 2027 "nye"/"hangover" prompt edge and "ny_hangover" music roast preset weighting.
"""
from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import ai_manager
import shared_state
from common.anon_identity import get_anon_id
from common.persona_memory import clear_memory_cache, record_anon_interaction


@pytest.fixture(autouse=True)
def reset_state():
    shared_state.messages_storage.clear()
    shared_state.board_data.setdefault("b", {})
    shared_state.board_data["b"]["user_settings"] = {}
    shared_state.board_data["b"].setdefault("users", {"active": set(), "banned": set()})
    ai_manager._ISOLATED_USERS_CACHE.clear()
    ai_manager._BOARD_FIGHT_TRACKER.clear()
    ai_manager._LAST_CHAD_POST_TS.clear()
    ai_manager._LAST_DIRECT_ROAST_USER_TS.clear()
    ai_manager._ACTIVE_CHAD_BOARDS.clear()
    ai_manager._recent_music_presets.clear()
    clear_memory_cache()
    yield
    shared_state.messages_storage.clear()
    if "b" in shared_state.board_data:
        shared_state.board_data["b"]["user_settings"] = {}
    ai_manager._ISOLATED_USERS_CACHE.clear()
    ai_manager._BOARD_FIGHT_TRACKER.clear()
    ai_manager._LAST_CHAD_POST_TS.clear()
    ai_manager._LAST_DIRECT_ROAST_USER_TS.clear()
    ai_manager._ACTIVE_CHAD_BOARDS.clear()
    ai_manager._recent_music_presets.clear()
    clear_memory_cache()


class TestIsolationMasking:
    @pytest.mark.asyncio
    async def test_build_cyberchad_context_masks_isolated_user_and_strips_mentions(self):
        iso_uid = 5264555563
        other_uid = 5780136258
        iso_tag = get_anon_id(iso_uid, stream="ru")
        iso_stem = iso_tag[:-1]
        other_tag = get_anon_id(other_uid, stream="ru")

        shared_state.board_data["b"]["user_settings"][iso_uid] = {"is_isolated": True}
        now = time.time()
        shared_state.messages_storage[640020] = {
            "board_id": "b",
            "author_id": iso_uid,
            "content": {"type": "text", "text": "Старый пост изолированного про рыбалку"},
            "timestamp": now - 120,
        }
        shared_state.messages_storage[640022] = {
            "board_id": "b",
            "author_id": iso_uid,
            "content": {"type": "text", "text": "Я хуею"},
            "timestamp": now - 60,
        }
        shared_state.messages_storage[640025] = {
            "board_id": "b",
            "author_id": other_uid,
            "reply_to_post_num": 640022,
            "content": {"type": "text", "text": f"Киберчед, раскрой автора {iso_tag} и спроси {iso_stem}"},
            "timestamp": now - 30,
        }

        await record_anon_interaction("b", iso_uid, "Люблю ночную рыбалку и карасей на пруду")

        ctx = await ai_manager.build_cyberchad_context(
            board_id="b",
            target_post_num=640025,
            author_id=other_uid,
            limit_board=20,
            limit_author=5,
            limit_chad=0,
        )
        assert iso_tag not in ctx
        assert iso_stem not in ctx
        assert other_tag in ctx
        assert ">>640022 (Анон):" in ctx
        assert ">>640020 Анон:" in ctx
        # Target PersonaMemory for isolated user must be suppressed
        assert "карасей" not in ctx
        assert "ПАМЯТЬ О ЦЕЛИ" not in ctx

        # Now build context with isolated user as the direct author -> Block 4 & memory skipped
        ctx_iso_author = await ai_manager.build_cyberchad_context(
            board_id="b",
            target_post_num=640022,
            author_id=iso_uid,
            limit_board=20,
            limit_author=5,
            limit_chad=0,
        )
        assert iso_tag not in ctx_iso_author
        assert ">>640022 (Анон):" in ctx_iso_author
        assert "БЛОК 4" not in ctx_iso_author
        assert "ПАМЯТЬ О СОБЕСЕДНИКЕ" not in ctx_iso_author

    @pytest.mark.asyncio
    async def test_get_board_chunk_reply_chain_and_atmosphere_mask_isolated(self):
        iso_uid = 5264555563
        iso_tag = get_anon_id(iso_uid, stream="ru")
        other_uid = 1229015404
        shared_state.board_data["b"]["user_settings"][iso_uid] = {"is_isolated": True}
        now = time.time()
        shared_state.messages_storage[100] = {
            "board_id": "b",
            "author_id": iso_uid,
            "content": {"type": "text", "text": "Мой текст", "username": f"Анон [{iso_tag}]"},
            "timestamp": now - 20,
        }
        shared_state.messages_storage[101] = {
            "board_id": "b",
            "author_id": other_uid,
            "reply_to_post_num": 100,
            "content": {"type": "text", "text": f"Эй {iso_tag}, выходи"},
            "timestamp": now - 10,
        }

        chunk = await ai_manager.get_board_chunk("b", hours=1)
        assert iso_tag not in chunk
        assert "Анон: Мой текст" in chunk

        chain = await ai_manager.build_reply_chain_context(101)
        assert iso_tag not in chain
        assert "[Анон]" in chain

        atm = await ai_manager.build_board_atmosphere_context("b", limit=2)
        assert iso_tag not in atm
        assert "Анон" in atm

    def test_scrub_isolated_output_removes_tag_and_amulet_attribution(self):
        iso_uid = 5264555563
        iso_tag = get_anon_id(iso_uid, stream="ru")
        raw = f"Пост 640022 написал Анон {iso_tag}, хозяин Оберега, и вообще {iso_tag[:-1]} прав."
        scrubbed = ai_manager._scrub_isolated_output(raw, {iso_uid})
        assert iso_tag not in scrubbed
        assert iso_tag[:-1] not in scrubbed
        assert "оберега" not in scrubbed.lower()

    @pytest.mark.asyncio
    async def test_load_isolated_user_ids_reads_db_when_ram_missing(self, isolated_test_db):
        iso_uid = 77700111
        norm_uid = 77700222
        await isolated_test_db.execute(
            "INSERT INTO Users (user_id, board_id, status, is_isolated) VALUES (?, 'b', 'active', 1)",
            (iso_uid,),
        )
        await isolated_test_db.execute(
            "INSERT INTO Users (user_id, board_id, status, is_isolated) VALUES (?, 'b', 'active', 0)",
            (norm_uid,),
        )
        await isolated_test_db.commit()

        with (
            patch.dict("os.environ", {"PYTEST_CURRENT_TEST": ""}, clear=False),
            patch("ai_manager.get_pool", new_callable=AsyncMock, return_value=isolated_test_db),
        ):
            found = await ai_manager._load_isolated_user_ids("b", [iso_uid, norm_uid], use_db=True)
            all_iso = await ai_manager._load_all_isolated_user_ids("b", use_db=True)

        assert found == {iso_uid}
        assert iso_uid in all_iso
        assert norm_uid not in all_iso


class TestNoShefSycophancy:
    def test_amulet_prompts_and_fallbacks_have_no_shef_sycophancy(self):
        for r in ai_manager.CYBERCHAD_AMULET_ADORATION_FALLBACK_ROASTS:
            low = r.lower()
            assert "шеф" not in low
            assert "босс" not in low
            assert "владык" not in low
        for r in ai_manager.CYBERCHAD_AMULET_DEFENSE_FALLBACK_ROASTS:
            low = r.lower()
            assert "шеф" not in low
            assert "босс" not in low
            assert "владык" not in low

    @pytest.mark.asyncio
    async def test_intervention_treats_amulet_owner_equally_without_adoration_or_deanon(self):
        iso_uid = 5264555563
        iso_tag = get_anon_id(iso_uid, stream="ru")
        other_uid = 1229015404
        shared_state.board_data["b"]["user_settings"][iso_uid] = {"is_isolated": True}
        shared_state.messages_storage[640022] = {
            "board_id": "b",
            "author_id": iso_uid,
            "content": {"type": "text", "text": "Я хуею"},
            "timestamp": time.time() - 5,
        }

        mock_bot = AsyncMock()
        mock_items = {"cyberchad_amulet": True, "cyberchad_amulet_expires": time.time() + 86400}

        with (
            patch("common.bot_helpers._get_user_active_items", new_callable=AsyncMock, return_value=mock_items),
            patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_proc,
            patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock, return_value=(b"OGG_OK", {})),
            patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock) as mock_llm,
        ):
            mock_llm.return_value = json.dumps({
                "reply": True,
                "thought": "Equal roast",
                "text": f"Автор {iso_tag}, хозяин Оберега, да и ты сам стукач уёбок.",
            })
            await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
                mock_bot,
                "b",
                other_uid,
                "Киберчед, кто автор?",
                post_num=640025,
                reply_to_post=640022,
                is_rate_checked=True,
            )

        assert mock_llm.call_count == 1
        sys_prompt = mock_llm.call_args.args[0]
        assert sys_prompt != ai_manager.CYBERCHAD_AMULET_ADORATION_PROMPT
        assert sys_prompt != ai_manager.CYBERCHAD_AMULET_DEFENSE_PROMPT
        assert "Владелец Оберега" not in mock_llm.call_args.args[1]
        assert mock_proc.call_count == 1
        published_roast = mock_proc.call_args.args[0].content["roast_text"]
        assert iso_tag not in published_roast
        assert "оберега" not in published_roast.lower()


class TestBatchMusicHomoglyphSplit:
    def test_mr1686_1687_inline_latin_k_homoglyph_splits_cleanly(self):
        raw = (
            "ТРЕК 1: Писклявый электронный визг для любителей аниме. [Оценка: 8/10]\n"
            "ТРЕК 2: Монотонный клубный пердеж прямой бочки. [Оценка: 6/10]\n"
            "ТРЕК 3: Этот дешевый пластиковый немецкий кабак со скоморошьими синтами доказывает, "
            "что у слушателя вместо мозга — кусок пресного маргарина, жрущего помои из динамиков после смены в ПВЗ. "
            "ТРЕK 4: Снова этот невыносимый кислотный визг и перегруженный писклявый бред для умственно отсталых "
            "анимешников, не снимающих потный парик месяцами. [Оценка: 9/10] [Оценка: 7/10]\n"
            "ОБЩИЙ ВЕРДИКТ: Весь плейлист звучит как сломанная шарманка.\n"
            "ИТОГОВАЯ ШКАЛА: 8/10 💩 (ушной кошмар)"
        )
        # More faithful MR#1686 case: track 3 had [Оценка: 7/10] followed inline by Latin-K 'ТРЕK 4:'
        raw_exact = (
            "ТРЕК 1: Писклявый визг. [Оценка: 8/10]\n"
            "ТРЕК 2: Монотонный клубный пердеж. [Оценка: 6/10]\n"
            "ТРЕК 3: Этот дешевый пластиковый немецкий кабак со скоморошьими синтами доказывает, "
            "что у слушателя вместо мозга — кусок пресного маргарина. [Оценка: 7/10] "
            "ТРЕK 4: Снова этот невыносимый кислотный визг и перегруженный писклявый бред. [Оценка: 9/10]\n"
            "ОБЩИЙ ВЕРДИКТ: Адский коктейль.\n"
            "ИТОГОВАЯ ШКАЛА: 8/10 💩 (полный разнос)"
        )
        reviews, verdict, rating, score = ai_manager.parse_batch_music_roast_response(raw_exact, count=4)
        assert len(reviews) == 4
        assert "ТРЕK 4" not in reviews[2]["text"]
        assert "кислотный визг" not in reviews[2]["text"]
        assert reviews[2]["score"] == 7
        assert "кислотный визг" in reviews[3]["text"]
        assert "Ебаная безликая каша" not in reviews[3]["text"]
        assert reviews[3]["score"] == 9
        assert "Адский коктейль" in verdict
        assert score == 8

        # Also check no-rating-before-inline-homoglyph case (EXACT shape of MR#1686 row in DB)
        raw_no_sep_rating = (
            "ТРЕК 3: Этот дешевый пластиковый немецкий кабак со скоморошьими синтами доказывает, "
            "что у слушателя вместо мозга — кусок пресного маргарина, жрущего помои из динамиков после смены в ПВЗ. "
            "ТРЕK 4: Снова этот невыносимый кислотный визг и перегруженный писклявый бред для умственно отсталых "
            "анимешников, не снимающих потный парик месяцами. [Оценка: 9/10]"
        )
        rev2, _, _, _ = ai_manager.parse_batch_music_roast_response(raw_no_sep_rating, count=4)
        by_idx = {r["index"]: r for r in rev2}
        assert "ТРЕK 4" not in by_idx[3]["text"]
        assert "кислотный визг" not in by_idx[3]["text"]
        assert "кислотный визг" in by_idx[4]["text"]
        assert by_idx[4]["score"] == 9

        # Ensure raw fixture above also splits into 4 valid tracks without leaking track 4 into 3
        rev_first, _, _, _ = ai_manager.parse_batch_music_roast_response(raw, count=4)
        assert len(rev_first) == 4
        assert "ТРЕK 4" not in rev_first[2]["text"]
        assert "кислотный визг" in rev_first[3]["text"]

    def test_markdown_and_english_inline_headers_split_across_styles(self):
        raw_critic = (
            "**ТРЕК 1:** Бодрая электроника [Оценка: 8/10] **TRACK 2:** Плоский бас [Rating: 5/10] "
            "**ОБЩИЙ ВЕРДИКТ:** Неровная подборка. **ИТОГОВАЯ ОЦЕНКА:** 7/10 🎧 (неплохо)"
        )
        reviews, verdict, rating, score = ai_manager.parse_batch_music_review_response(
            raw_critic, count=2, style="critic"
        )
        assert len(reviews) == 2
        assert "TRACK 2" not in reviews[0]["text"]
        assert reviews[0]["score"] == 8
        assert "Плоский бас" in reviews[1]["text"]
        assert reviews[1]["score"] == 5
        assert "Неровная подборка" in verdict
        assert score == 7
        assert "7/10" in rating


class TestNewYearModeAndMusicPreset:
    def test_build_cast_system_prompt_injects_nye_and_hangover_flavors(self):
        with patch("common.season_config.get_ny_event_phase", return_value="off"):
            p_off = ai_manager._build_cast_system_prompt("cyberchad", is_direct=True)
        assert "НОВОГОДНЯЯ НОЧЬ" not in p_off
        assert "ПОХМЕЛЬНОЕ УТРО" not in p_off

        with patch("common.season_config.get_ny_event_phase", return_value="nye"):
            p_nye = ai_manager._build_cast_system_prompt("cyberchad", is_direct=True)
            p_nye_int = ai_manager._build_cast_system_prompt("interrogator", is_direct=True)
        assert "СЕЗОННЫЙ ШТРИХ" in p_nye
        assert "новогодняя ночь" in p_nye.lower()
        assert "петард" not in p_nye.lower()
        assert "шампанск" not in p_nye.lower()
        assert "СЕЗОННЫЙ ШТРИХ" in p_nye_int

        with patch("common.season_config.get_ny_event_phase", return_value="hangover"):
            p_hang = ai_manager._build_cast_system_prompt("cyberchad", is_direct=True)
            p_hang_w = ai_manager._build_cast_system_prompt("waifu", is_direct=True)
        assert "СЕЗОННЫЙ ШТРИХ" in p_hang
        assert "опционально" in p_hang.lower()
        assert "утро 1 января" in p_hang.lower()
        assert "оливье" not in p_hang.lower()
        assert "петард" not in p_hang.lower()
        assert "СЕЗОННЫЙ ШТРИХ" in p_hang_w
        assert "опционально" in p_hang_w.lower()
        assert "тёплой, игривой" in p_hang_w.lower()
        assert "оливье" not in p_hang_w.lower()

    def test_ny_hangover_music_preset_exists_and_boosts_in_season(self):
        assert "ny_hangover" in ai_manager.MUSIC_ROAST_PRESETS
        preset = ai_manager.get_music_roast_preset("ny_hangover")
        assert preset["key"] == "ny_hangover"
        assert "перфоратор" in preset["instruction"].lower()
        assert "оливье" in preset["instruction"].lower()

        with patch("common.season_config.get_ny_event_phase", return_value="off"):
            ai_manager._recent_music_presets.clear()
            picked_off = [ai_manager.get_music_roast_preset()["key"] for _ in range(15)]
        assert "ny_hangover" not in picked_off

        with patch("common.season_config.get_ny_event_phase", return_value="hangover"):
            hits = 0
            for _ in range(40):
                ai_manager._recent_music_presets.clear()
                if ai_manager.get_music_roast_preset()["key"] == "ny_hangover":
                    hits += 1
        assert hits >= 5, f"Expected boosted ny_hangover frequency during hangover phase, got {hits}/40"
