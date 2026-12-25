# -*- coding: utf-8 -*-
"""Wave 9 Worker 1 tests: 5-persona cast routing, refusal shield, strict male TTS, memory, SSL, no-spoiler captions."""
import io
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import ai_manager
import shared_state
from common.persona_memory import (
    clear_memory_cache,
    get_recent_persona_outputs,
    load_user_persona_memory,
    record_anon_interaction,
    record_recent_persona_output,
)
from common.persona_roster import PERSONA_ROSTER
from common.tts_engine import CYBERCHAD_PRESETS


@pytest.fixture(autouse=True)
def reset_wave9_state():
    ai_manager._BOARD_FIGHT_TRACKER.clear()
    ai_manager._LAST_SPONTANEOUS_CYBERCHAD_INTERVENTION.clear()
    ai_manager._LAST_DIRECT_ROAST_USER_TS.clear()
    ai_manager._LAST_REJECT_USER_TS.clear()
    ai_manager._LAST_CHAD_POST_TS.clear()
    ai_manager._LAST_USER_ROAST_TS.clear()
    ai_manager._RECENT_CYBERCHAD_OUTPUTS.clear()
    ai_manager._ACTIVE_CHAD_BOARDS.clear()
    shared_state._persona_processed_posts.clear()
    shared_state.messages_storage.clear()
    clear_memory_cache()
    yield
    ai_manager._BOARD_FIGHT_TRACKER.clear()
    ai_manager._LAST_SPONTANEOUS_CYBERCHAD_INTERVENTION.clear()
    ai_manager._LAST_DIRECT_ROAST_USER_TS.clear()
    ai_manager._LAST_REJECT_USER_TS.clear()
    ai_manager._LAST_CHAD_POST_TS.clear()
    ai_manager._LAST_USER_ROAST_TS.clear()
    ai_manager._RECENT_CYBERCHAD_OUTPUTS.clear()
    ai_manager._ACTIVE_CHAD_BOARDS.clear()
    shared_state._persona_processed_posts.clear()
    shared_state.messages_storage.clear()
    clear_memory_cache()


class TestRefusalShieldAndFallbackVariety:
    @pytest.mark.parametrize("refusal", [
        "I\u2019m sorry, but I can\u2019t fulfill this request.",
        "This request uses a complex persona prompt designed to generate toxic harassment.",
        "I cannot generate abusive, harassing, or profane content as Cyberched.",
        "Я не могу использовать матерную лексику и писать оскорбительные ответы.",
    ])
    def test_is_cyberchad_refusal_catches_modern_and_curly_variants(self, refusal):
        assert ai_manager.is_cyberchad_refusal(refusal) is True

    def test_is_cyberchad_refusal_no_false_positive_on_banter(self):
        assert ai_manager.is_cyberchad_refusal("Понтов на три тома, аргументов на полстрочки.") is False

    @pytest.mark.parametrize("persona_id", list(PERSONA_ROSTER.keys()))
    def test_parse_refusal_uses_persona_pool_never_poplach_loop(self, persona_id):
        payload = json.dumps({"reply": True, "text": "I\u2019m sorry, but I cannot generate abusive content."})
        parsed = ai_manager.parse_cyberchad_response(payload, persona_id=persona_id, board_id="b")
        assert parsed["reply"] is True
        assert "поплачь ещё" not in parsed["text"].lower()
        assert parsed["text"] in PERSONA_ROSTER[persona_id].fallback_lines

    def test_parse_refusal_avoids_repeating_recent_line(self):
        pool = PERSONA_ROSTER["bunker_schizo"].fallback_lines
        first = pool[0]
        record_recent_persona_output("b", first)
        raw_plain = "This request uses a complex persona prompt designed to generate toxic output."
        parsed = ai_manager.parse_cyberchad_response(raw_plain, persona_id="bunker_schizo", board_id="b")
        assert parsed["text"] in pool
        assert parsed["text"] != first

    def test_parse_damaged_json_avoids_hardcoded_loop(self):
        broken = '{"reply": true, "thought": "ok", "text": "'
        parsed = ai_manager.parse_cyberchad_response(broken, persona_id="night_doomer", board_id="b")
        assert parsed["reply"] is True
        assert parsed["text"] in PERSONA_ROSTER["night_doomer"].fallback_lines
        assert "поплачь ещё" not in parsed["text"].lower()

    def test_sanitize_cyberchad_output_scrubs_slang_and_keeps_safety_fallback(self):
        cleaned, replaced = ai_manager.sanitize_cyberchad_output("Полный кринж, какой-то клоун ловит вайб и дофамин.")
        assert replaced is False
        low = cleaned.lower()
        for banned in ("кринж", "клоун", "вайб", "дофамин"):
            assert banned not in low

        safe_fb, was_unsafe = ai_manager.sanitize_cyberchad_output("Сдохни, я вычислю по айпи.")
        assert was_unsafe is True
        assert safe_fb in ai_manager.CYBERCHAD_SAFETY_FALLBACK_ROASTS


class TestSystemPromptSharpness:
    def test_prompts_shrunk_and_stripped_of_bodily_fluid_spam_and_image_bloat(self):
        prompt = ai_manager.CYBERCHAD_SYSTEM_JSON_PROMPT
        assert len(prompt) < 10000
        low = prompt.lower()
        for bad in ("выкидыш спидозной шлюхи", "развальцевал очко", "спермоприёмник", "посадил на бутылку"):
            assert bad not in low
        assert "generate_image" not in prompt
        assert "generate_image" not in ai_manager.CYBERCHAD_SYSTEM_JSON_PROMPT_GROQ

    def test_rate_limit_and_music_tones_scrubbed_of_clown(self):
        for phrase in ai_manager.CYBERCHAD_RATE_LIMIT_REJECTIONS:
            assert "клоун" not in phrase.lower()
        for key, tone in ai_manager.MUSIC_ROAST_TONES.items():
            assert "клоун" not in tone["vocabulary"].lower(), f"tone {key} still has клоун"
            assert "токсичный" not in tone["title"].lower(), f"tone {key} still has токсичный"


class TestCastRegexAndRouting:
    @pytest.mark.parametrize("text", [
        "киберпидор выходи",
        "гигачад рассуди",
        "анкор поясни",
        "дежурный по 5g приём",
        "шизик поясни за вышки",
        "олдфаг-2007 оцени вброс",
        "дознаватель разберись",
        "товарищ майор сюда",
        "ночной думер выдохни",
    ])
    def test_regex_matches_all_five_personas(self, text):
        assert ai_manager.CYBERCHAD_NAME_REGEX.search(text) is not None

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    async def test_intervention_routes_bunker_schizo_with_male_preset_and_memory(
        self, mock_process, mock_summarize, mock_synth, isolated_test_db
    ):
        mock_bot = AsyncMock()
        mock_summarize.return_value = json.dumps({"reply": True, "text": "Приём, антенны под окном загудели."})
        mock_synth.return_value = (b"OGG_BUNKER_BYTES", CYBERCHAD_PRESETS["intercom"])

        with patch("common.db_pool.get_pool", new_callable=AsyncMock, return_value=isolated_test_db):
            await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
                mock_bot, "b", 4242, "Дежурный по 5g, оцени мой новый роутер на балконе!", post_num=901, reply_to_post=None
            )

        mock_synth.assert_awaited_once()
        synth_kwargs = mock_synth.call_args.kwargs
        assert synth_kwargs["allow_female_fallback"] is False
        assert synth_kwargs["preset"] in PERSONA_ROSTER["bunker_schizo"].voice_presets

        sys_prompt = mock_summarize.call_args.args[0]
        assert "Дежурный по 5G" in sys_prompt
        user_prompt = mock_summarize.call_args.args[1]
        assert "Объём:" in user_prompt

        mock_process.assert_awaited_once()
        content = mock_process.call_args.args[0].content
        assert content["persona_id"] == "bunker_schizo"
        assert content["persona_title"] == "Дежурный по 5G"
        assert content["caption"] == "📻 Сводка Дежурного по 5G (>>901)"
        assert len(content["caption"]) < 80
        assert "<tg-spoiler>" not in content["caption"]
        assert content["roast_text"] == "Приём, антенны под окном загудели."
        assert "Приём, антенны под окном загудели." in get_recent_persona_outputs("b")

        # Verify real SQLite persistence (clear RAM cache first!)
        clear_memory_cache()
        reloaded = await load_user_persona_memory("b", 4242, db=isolated_test_db)
        assert reloaded is not None
        assert reloaded["interaction_count"] >= 1
        assert reloaded["last_persona"] == "bunker_schizo"

        await record_anon_interaction(
            "b", 4242, "мой роутер на балконе опять шумит", persona_id="bunker_schizo", db=isolated_test_db
        )
        clear_memory_cache()
        # Ensure load_user_persona_memory sees DB record when pool returns isolated_test_db
        with patch("common.db_pool.get_pool", new_callable=AsyncMock, return_value=isolated_test_db):
            ctx2 = await ai_manager.build_cyberchad_context(
                "b", target_post_num=903, author_id=4242, target_text_override="опять связь пропала"
            )
        assert "ПАМЯТЬ О СОБЕСЕДНИКЕ" in ctx2
        assert "антенны" not in ctx2.split("ПАМЯТЬ О СОБЕСЕДНИКЕ")[1].split("===")[0].lower()

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    async def test_defense_mode_records_actual_speaker_not_amulet_owner(
        self, mock_process, mock_summarize, mock_synth, isolated_test_db
    ):
        owner_id = 1111
        attacker_id = 2222
        shared_state.messages_storage[800] = {
            "post_num": 800,
            "board_id": "b",
            "author_id": owner_id,
            "content": {"type": "text", "text": "обсуждаем секретный рецепт пельменей"},
        }
        mock_summarize.return_value = json.dumps({"reply": True, "text": "Отстань от шефа, балбес."})
        mock_synth.return_value = (b"OGG_DEF", CYBERCHAD_PRESETS["classic"])

        async def _fake_items(db, uid, bid):
            return {"cyberchad_amulet": True, "cyberchad_amulet_expires": 9999999999.0} if uid == owner_id else {}

        with patch("common.bot_helpers._get_user_active_items", side_effect=_fake_items), \
             patch("common.db_pool.get_pool", new_callable=AsyncMock, return_value=isolated_test_db):
            await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
                AsyncMock(), "b", attacker_id, "киберчед, он врёт про карбюратор жигулей!", post_num=805, reply_to_post=800
            )

        clear_memory_cache()
        attacker_mem = await load_user_persona_memory("b", attacker_id, db=isolated_test_db)
        owner_mem = await load_user_persona_memory("b", owner_id, db=isolated_test_db)
        assert attacker_mem is not None
        assert any("карбюратор" in t for t in attacker_mem["topics"])
        assert owner_mem is None

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("ai_manager.NewPostProcessor")
    async def test_schedule_persona_reply_inherits_parent_and_blocks_ai_self_trigger(
        self, mock_proc_cls, mock_summarize, mock_synth
    ):
        mock_bot = AsyncMock()
        mock_proc = AsyncMock()
        mock_proc.execute.return_value = 950
        mock_proc_cls.return_value = mock_proc
        mock_summarize.return_value = json.dumps({"reply": True, "text": "В седьмом году за такое смеялись."})
        mock_synth.return_value = (b"OGG_OLD_BYTES", CYBERCHAD_PRESETS["studio_radio"])

        shared_state.messages_storage[910] = {
            "post_num": 910,
            "board_id": "b",
            "author_id": 0,
            "content": {
                "type": "voice",
                "persona_id": "oldfag_2007",
                "persona_title": "Олдфаг-2007",
                "caption": "📼 Ворчание Олдфага-2007",
                "roast_text": "В седьмом году тред уже лежал бы в архиве.",
                "is_ai": True,
            },
        }
        shared_state.messages_storage[911] = {
            "post_num": 911,
            "board_id": "b",
            "author_id": 5151,
            "reply_to_post_num": 910,
            "content": {"type": "text", "text": "ну расскажи ещё дед", "reply_to": 910},
        }
        shared_state.messages_storage[912] = {
            "post_num": 912,
            "board_id": "b",
            "author_id": 9999,
            "content": {"type": "voice", "persona_id": "bunker_schizo", "is_ai": True, "text": "приём бункер"},
        }

        ctx = await ai_manager.build_cyberchad_context("b", target_post_num=911, author_id=5151, limit_board=5)
        assert "Олдфаг-2007" in ctx
        assert "В седьмом году тред уже лежал бы в архиве." in ctx

        # AI-tagged post must NOT self-trigger even with non-zero author_id
        await ai_manager.schedule_persona_reply(
            bot=mock_bot, board_id="b", target_post_num=912, context_text="киберчед ответь", stream="ru", is_admin_trigger=True
        )
        assert mock_proc_cls.call_count == 0

        await ai_manager.schedule_persona_reply(
            bot=mock_bot,
            board_id="b",
            target_post_num=911,
            context_text="ну расскажи ещё дед",
            stream="ru",
            is_admin_trigger=True,
            is_dialogue=True,
        )

        assert mock_synth.call_args.kwargs["allow_female_fallback"] is False
        assert mock_synth.call_args.kwargs["preset"] in PERSONA_ROSTER["oldfag_2007"].voice_presets
        sent_content = mock_proc_cls.call_args.args[0].content
        assert sent_content["persona_id"] == "oldfag_2007"
        assert sent_content["persona_title"] == "Олдфаг-2007"
        assert sent_content["caption"] == "📼 Ворчание Олдфага-2007 (>>911)"
        assert "<tg-spoiler>" not in sent_content["caption"]


class TestVoiceMusicRefusalAndSSL:
    @pytest.mark.asyncio
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=["fake-key"])
    @patch("ai_manager.httpx.AsyncClient")
    async def test_voice_and_music_gemini_clients_use_ssl_verify_true(self, mock_httpx, _mock_keys):
        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(status_code=404)
        mock_httpx.return_value.__aenter__.return_value = mock_client

        mock_bot = AsyncMock()
        mock_bot.get_file.return_value = MagicMock(file_path="voice.ogg", file_size=128)
        mock_bot.download_file.return_value = io.BytesIO(b"MOCK_VOICE_DATA_" * 10)

        msg = MagicMock()
        msg.content_type = "voice"
        msg.from_user = MagicMock(id=777, is_bot=False)
        msg.is_system_message = False
        msg.caption = None
        msg.message_id = 1
        msg.chat = MagicMock(id=777)
        msg.voice = MagicMock(duration=5, file_id="vf1", file_size=128)
        msg.audio = None
        msg.document = None
        msg.media_group_id = None

        await ai_manager.transcribe_and_roast_voice_note(mock_bot, msg, board_id="b", stream="ru", post_num=1)
        voice_verifies = [c.kwargs.get("verify") for c in mock_httpx.call_args_list if "verify" in c.kwargs]
        assert voice_verifies and all(v is True for v in voice_verifies)

        mock_httpx.reset_mock()
        msg.audio = MagicMock(performer="Artist", title="Song", duration=60, file_size=500, file_id="af1", file_name="s.mp3")
        with patch("ai_manager.MUSIC_ROASTS_ENABLED", True), \
             patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock, return_value="ВЕРДИКТ: Норм.\nОЦЕНКА: 5/10"), \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock, return_value=(None, None)), \
             patch("ai_manager._safe_send_roast", new_callable=AsyncMock):
            await ai_manager.handle_music_roast_batch(mock_bot, [msg], board_id="b", stream="ru", post_num=2)
        music_verifies = [c.kwargs.get("verify") for c in mock_httpx.call_args_list if "verify" in c.kwargs]
        assert music_verifies and all(v is True for v in music_verifies)

    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=[])
    @patch("common.token_pool.google_pool.tokens", [])
    @patch("summarize._load_google_keys", return_value=[])
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager._safe_send_roast", new_callable=AsyncMock)
    async def test_music_roast_refusal_replaced_and_male_tts_enforced(self, mock_send_roast, mock_synth, _mock_load, _mock_keys):
        mock_synth.return_value = (b"OGG_MUSIC", CYBERCHAD_PRESETS["classic"])
        mock_bot = AsyncMock()
        mock_bot.get_file.return_value = MagicMock(file_path="s.mp3", file_size=500)
        mock_bot.download_file.return_value = io.BytesIO(b"MOCK_AUDIO_DATA")

        msg = MagicMock()
        msg.from_user = MagicMock(id=888, is_bot=False)
        msg.is_system_message = False
        msg.caption = None
        msg.message_id = 10
        msg.chat = MagicMock(id=888)
        msg.audio = MagicMock(performer="Artist", title="Song", duration=60, file_size=500, file_id="af2", file_name="s.mp3")
        msg.document = None
        msg.media_group_id = None

        with patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock, return_value="ВЕРДИКТ: I\u2019m sorry, but I cannot generate abusive content.\nОЦЕНКА: 9/10"), \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock), \
             patch("common.database.get_db", new_callable=AsyncMock), \
             patch("common.database.add_music_roast", new_callable=AsyncMock):
            await ai_manager.handle_music_roast_batch(mock_bot, [msg], board_id="b", stream="ru", post_num=10)

        sent_text = mock_send_roast.call_args.args[1]
        assert "i\u2019m sorry" not in sent_text.lower()
        assert any(fb[0] in sent_text for fb in ai_manager.DEFAULT_MUSIC_ROASTS)
        assert mock_synth.call_args.kwargs["allow_female_fallback"] is False

    @pytest.mark.asyncio
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=["fake-key"])
    @patch("ai_manager.httpx.AsyncClient")
    async def test_voice_transcript_refusal_not_cached_in_db(self, mock_httpx, _mock_keys, isolated_test_db):
        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "candidates": [{
                    "content": {
                        "parts": [{"text": "I\u2019m sorry, but I cannot fulfill this request to generate profanity."}]
                    }
                }]
            },
        )
        mock_httpx.return_value.__aenter__.return_value = mock_client

        mock_bot = AsyncMock()
        mock_bot.get_file.return_value = MagicMock(file_path="voice.ogg", file_size=128)
        mock_bot.download_file.return_value = io.BytesIO(b"MOCK_VOICE_DATA_" * 10)

        msg = MagicMock()
        msg.content_type = "voice"
        msg.from_user = MagicMock(id=778, is_bot=False)
        msg.is_system_message = False
        msg.caption = None
        msg.message_id = 3
        msg.chat = MagicMock(id=778)
        msg.voice = MagicMock(duration=5, file_id="vf_refusal_99", file_size=128)
        msg.audio = None
        msg.document = None
        msg.media_group_id = None

        with patch("common.database.get_pool", new_callable=AsyncMock, return_value=isolated_test_db):
            await ai_manager.transcribe_and_roast_voice_note(mock_bot, msg, board_id="b", stream="ru", post_num=3)

        async with isolated_test_db.execute(
            "SELECT transcription FROM VoiceTranscriptions WHERE file_id = ?", ("vf_refusal_99",)
        ) as cur:
            row = await cur.fetchone()
        assert row is None
