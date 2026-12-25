# -*- coding: utf-8 -*-
"""
Tests for Upgraded Cyberchad:
1. Rich context building (30 thread posts, media Vision tags, VoiceTranscriptions, author history, past chad replies).
2. JSON Schema parsing with robust markdown/fallback extraction.
3. Reply refusal mechanism ({"reply": false} triggers silent skip without TTS/posting).
4. Full synonym regex matching for Cyberchad names and aliases.
5. Replacement of legacy PersonaBot with Cyberchad in schedule_persona_reply and execute_auto_roast.
"""

import json
import pytest
from unittest.mock import AsyncMock, patch

import shared_state
from common.tts_engine import CYBERCHAD_PRESETS
from ai_manager import (
    CYBERCHAD_NAME_REGEX,
    CYBERCHAD_SYSTEM_JSON_PROMPT,
    CHAD_MOOD_FLAVORS,
    CHAD_AMULET_ADORATION_MOODS,
    CHAD_AMULET_DEFENSE_MOODS,
    select_cyberchad_mood,
    select_cyberchad_amulet_mood,
    _RECENT_CHAD_MOODS,
    _RECENT_AMULET_MOODS,
    parse_cyberchad_response,
    build_cyberchad_context,
    register_post_and_maybe_trigger_cyberchad_intervention,
    schedule_persona_reply,
    _BOARD_FIGHT_TRACKER,
    _LAST_SPONTANEOUS_CYBERCHAD_INTERVENTION,
    _LAST_DIRECT_ROAST_USER_TS,
)


@pytest.fixture(autouse=True)
def clean_test_state():
    _BOARD_FIGHT_TRACKER.clear()
    _LAST_SPONTANEOUS_CYBERCHAD_INTERVENTION.clear()
    _LAST_DIRECT_ROAST_USER_TS.clear()
    _RECENT_CHAD_MOODS.clear()
    _RECENT_AMULET_MOODS.clear()
    shared_state.messages_storage.clear()
    yield
    _BOARD_FIGHT_TRACKER.clear()
    _LAST_SPONTANEOUS_CYBERCHAD_INTERVENTION.clear()
    _LAST_DIRECT_ROAST_USER_TS.clear()
    _RECENT_CHAD_MOODS.clear()
    _RECENT_AMULET_MOODS.clear()
    shared_state.messages_storage.clear()


class TestCyberchadJSONParser:
    """Tests for parse_cyberchad_response robustness and refusal behavior."""

    def test_parse_valid_json_reply_true(self):
        raw = json.dumps({
            "reply": True,
            "thought": "Юзер понтуется, а сам сидит в треде без штанов. Размазываю.",
            "text": "Ты кого клоуном назвал, омежка?",
            "reason_if_skipped": "",
            "generate_image": False,
            "image_prompt": ""
        })
        parsed = parse_cyberchad_response(raw)
        assert parsed["reply"] is True
        assert parsed["thought"] == "Юзер понтуется, а сам сидит в треде без штанов. Размазываю."
        assert parsed["text"] == "Ты кого посмешищем назвал, омежка?"
        assert parsed["generate_image"] is False

    def test_parse_json_markdown_wrapped(self):
        raw = """
        Вот мой вердикт:
        ```json
        {
          "reply": true,
          "thought": "Сравнил его высер с реальностью.",
          "text": "Размазал тебя по фактам, сыч.",
          "reason_if_skipped": "",
          "generate_image": true,
          "image_prompt": "cyberpunk chad laughing at a soyjak"
        }
        ```
        """
        parsed = parse_cyberchad_response(raw)
        assert parsed["reply"] is True
        assert parsed["thought"] == "Сравнил его высер с реальностью."
        assert parsed["text"] == "Размазал тебя по фактам, сыч."
        assert parsed["generate_image"] is True
        assert parsed["image_prompt"] == "cyberpunk chad laughing at a soyjak"

    def test_parse_reply_false_refusal(self):
        raw = json.dumps({
            "reply": False,
            "thought": "Скучный односложный спам",
            "text": "",
            "reason_if_skipped": "Скучный односложный спам без зацепки",
            "generate_image": False,
            "image_prompt": ""
        })
        parsed = parse_cyberchad_response(raw)
        assert parsed["reply"] is False
        assert parsed["text"] == ""
        assert "Скучный" in parsed["reason_if_skipped"]

    def test_parse_text_fallback_valid(self):
        raw = "Хватит скулить в чате, иди траву потрогай."
        parsed = parse_cyberchad_response(raw)
        assert parsed["reply"] is True
        assert parsed["text"] == "Хватит скулить в чате, иди траву потрогай."

    def test_parse_text_refusal_phrase(self):
        raw = "Не буду отвечать на этот бессмысленный высер"
        parsed = parse_cyberchad_response(raw)
        assert parsed["reply"] is False


class TestCyberchadSystemPrompt:
    """Tests that CYBERCHAD_SYSTEM_JSON_PROMPT enforces 3-entity separation, 1-5 sentences, blocks 1-6, and zoomer ban."""

    def test_prompt_bans_zoomer_slang(self):
        prompt_lower = CYBERCHAD_SYSTEM_JSON_PROMPT.lower()
        # Prompt must explicitly ban tiktok/zoomer words
        assert "сыч" in prompt_lower
        assert "шкура" in prompt_lower
        assert "дединсайд" in prompt_lower
        assert "вайб" in prompt_lower
        assert "сигма" in prompt_lower
        assert "запрещен" in prompt_lower or "запрещено" in prompt_lower

    def test_prompt_enforces_3_entities_and_blocks(self):
        prompt_lower = CYBERCHAD_SYSTEM_JSON_PROMPT.lower()
        # 3 entities check
        assert "музыкальный роаст" in prompt_lower or "реакция на музыку" in prompt_lower
        assert "голосовых" in prompt_lower
        assert "разговорный киберчед" in prompt_lower

        # Blocks 1-5 check
        assert "блок 1" in prompt_lower
        assert "блок 2" in prompt_lower
        assert "блок 3" in prompt_lower
        assert "блок 4" in prompt_lower

        # Thought and schema checks
        assert "thought" in prompt_lower
        assert "реферальн" in prompt_lower

        # 1-4 sentences length rule
        assert "1 до 4" in prompt_lower or "1-4" in prompt_lower


class TestCyberchadNameRegex:
    """Tests that CYBERCHAD_NAME_REGEX captures all real aliases and variations."""

    @pytest.mark.parametrize("msg_text", [
        "киберчед поясни за шмот",
        "Кибер Чед, ты тут?",
        "кибер-чед разберись с ним",
        "киберчат го бухать",
        "кибер котлета выходи",
        "кибердед завалил тред",
        "нейрочед жги",
        "нейро чат что думаешь",
        "cyberchad answer me",
        "cyber_chad destroyed them",
    ])
    def test_regex_matches_valid_names(self, msg_text):
        assert CYBERCHAD_NAME_REGEX.search(msg_text) is not None

    @pytest.mark.parametrize("msg_text", [
        "чемодан вокзал россия",
        "очередной тред ни о чем",
        "привет аноны",
        "купил чадо за 500 рублей",
        "чед ты лучший",
        "чедик, поясни",
        "ответь чеду",
        "мы с чедом заодно",
        "чеду похуй",
        "гигачед",
        "он чед а я омега",
    ])
    def test_regex_does_not_false_positive(self, msg_text):
        assert CYBERCHAD_NAME_REGEX.search(msg_text) is None


class TestCyberchadContextBuilder:
    """Tests explicit blocks 1-6 context generation without dossier bloat."""

    @pytest.mark.asyncio
    async def test_build_cyberchad_context_datetime_timestamp_does_not_crash(self):
        from datetime import datetime, timezone
        from ai_manager import build_cyberchad_context, messages_storage, storage_lock

        async with storage_lock:
            messages_storage[9991] = {
                "board_id": "b",
                "author_id": 777,
                "timestamp": datetime.now(timezone.utc),
                "content": {"type": "text", "text": "прошлый пост юзера с datetime timestamp"}
            }
            messages_storage[9992] = {
                "board_id": "b",
                "author_id": 777,
                "timestamp": "2026-09-10 12:00:00",
                "content": {"type": "text", "text": "прошлый пост юзера с строковым timestamp"}
            }

        # Should not raise TypeError: unsupported operand type(s) for -: 'float' and 'datetime.datetime'
        context = await build_cyberchad_context(
            board_id="b",
            target_post_num=9992,
            author_id=777,
            limit_board=5,
            limit_author=5
        )
        assert "БЛОК 1" in context

    @pytest.mark.asyncio
    async def test_build_cyberchad_context_structure(self):
        # Seed an older parent post outside the 30-post window
        shared_state.messages_storage[50] = {
            "post_num": 50,
            "board_id": "b",
            "author_id": 999,
            "content": {"type": "text", "text": "старый важный пост на который отвечают"}
        }

        # Seed messages_storage in RAM
        shared_state.messages_storage[100] = {
            "post_num": 100,
            "board_id": "b",
            "author_id": 111,
            "content": {"type": "text", "text": "Всем привет в этом треде"}
        }
        shared_state.messages_storage[101] = {
            "post_num": 101,
            "board_id": "b",
            "author_id": 222,
            "content": {"type": "voice", "transcription": "я записал голосовуху про крипту"}
        }
        shared_state.messages_storage[102] = {
            "post_num": 102,
            "board_id": "b",
            "author_id": 0,
            "content": {"type": "voice", "caption": "🔥 Разъёб от Киберчеда", "text": "Очередной крипто-омежка скулит"}
        }
        shared_state.messages_storage[103] = {
            "post_num": 103,
            "board_id": "b",
            "author_id": 222,
            "reply_to_post_num": 50,
            "content": {"type": "text", "text": "киберчед ты сам омежка", "reply_to": 50}
        }

        context = await build_cyberchad_context(
            board_id="b",
            target_post_num=103,
            author_id=222,
            limit_board=3,
            limit_author=5,
            limit_chad=3
        )

        # Verify all explicit blocks 1-5 are present and correctly structured
        assert "=== [БЛОК 1: ЦЕЛЕВОЕ СООБЩЕНИЕ ДЛЯ ОТВЕТА (ЦЕЛЬ)] ===" in context
        assert ">>103" in context
        assert "киберчед ты сам омежка" in context

        assert "=== [БЛОК 2: ЦИТИРУЕМЫЙ РОДИТЕЛЬСКИЙ ПОСТ (ЕСЛИ ЭТО РЕПЛАЙ)] ===" in context
        assert ">>50" in context
        assert "старый важный пост на который отвечают" in context

        assert "=== [БЛОК 3: ИСТОРИЯ ЧАТА" in context
        assert "я записал голосовуху про крипту" in context

        assert "=== [БЛОК 4: ПРОШЛЫЕ СООБЩЕНИЯ ЭТОГО ЮЗЕРА (ДЛЯ ЛОВЛИ НА ПЕРЕОБУВАНИИ)] ===" in context
        assert "=== [БЛОК 5: ТВОИ ПРОШЛЫЕ ОТВЕТЫ (ЗАПРЕТ САМОПОВТОРОВ)] ===" in context
        assert "=== [БЛОК 6: СЕРВЕРНОЕ ВРЕМЯ (МСК)] ===" not in context

        # Verify no dossier bloat (no balance, no items query)
        assert "шекелей" not in context
        assert "инвентарь" not in context


class TestCyberchadInterventionRefusal:
    """Tests that reply: false causes silent skip without TTS or post creation."""

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    async def test_direct_reply_refusal_silent_skip(
        self, mock_process_post, mock_summarize, mock_synth_meta
    ):
        mock_bot = AsyncMock()
        # Model returns JSON with reply: False
        mock_summarize.return_value = json.dumps({
            "reply": False,
            "text": "",
            "reason_if_skipped": "Скучный банальный флуд"
        })

        shared_state.messages_storage[500] = {
            "post_num": 500,
            "author_id": 0,
            "content": {"type": "voice", "caption": "🔥 Разъёб от Киберчеда", "is_ai_roast": True}
        }

        await register_post_and_maybe_trigger_cyberchad_intervention(
            mock_bot, "b", 999, "ок",
            post_num=501, reply_to_post=500
        )

        # Must NOT call TTS or post new message!
        assert mock_synth_meta.call_count == 0
        assert mock_process_post.call_count == 0


class TestSchedulePersonaReplyReplacement:
    """Tests that schedule_persona_reply triggers Cyberchad instead of legacy Persona."""

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("ai_manager.NewPostProcessor")
    async def test_schedule_persona_reply_invokes_cyberchad(
        self, mock_processor_cls, mock_summarize, mock_synth_meta
    ):
        mock_bot = AsyncMock()
        mock_instance = AsyncMock()
        mock_instance.execute.return_value = 888
        mock_processor_cls.return_value = mock_instance

        mock_summarize.return_value = json.dumps({
            "reply": True,
            "text": "Пояснил за твой высер по понятиям борды.",
            "reason_if_skipped": "",
            "generate_image": False,
            "image_prompt": ""
        })
        mock_synth_meta.return_value = (b"CYBERCHAD_VOICE_PAYLOAD", CYBERCHAD_PRESETS["heavy_bass"])

        shared_state.messages_storage[777] = {
            "post_num": 777,
            "author_id": 12345,
            "content": {"type": "text", "text": "киберчед ответь на этот пост"}
        }

        await schedule_persona_reply(
            bot=mock_bot,
            board_id="b",
            target_post_num=777,
            context_text="киберчед ответь на этот пост",
            stream="ru",
            is_admin_trigger=True
        )

        # Verify NewPostProcessor was constructed with Cyberchad properties
        assert mock_processor_cls.call_count == 1
        ctx = mock_processor_cls.call_args[0][0]
        assert ctx.user_id == 0
        assert ctx.board_id == "b"
        assert ctx.reply_to_post == 777
        assert ctx.content["is_cyberchad"] is True
        assert ctx.content["is_ai_roast"] is True
        assert ctx.content["voice_bytes"] == b"CYBERCHAD_VOICE_PAYLOAD"
        assert ctx.content["caption"] == "🔥 Разъёб от Киберчеда (>>777)"

        # Verify execute was called
        mock_instance.execute.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("ai_manager.NewPostProcessor")
    async def test_schedule_persona_reply_aborts_if_tts_fails(
        self, mock_processor_cls, mock_summarize, mock_synth_meta
    ):
        mock_bot = AsyncMock()
        mock_summarize.return_value = json.dumps({
            "reply": True,
            "text": "Пояснил за твой высер по понятиям борды.",
            "reason_if_skipped": "",
            "generate_image": False,
            "image_prompt": ""
        })
        # TTS fails
        mock_synth_meta.return_value = None

        await schedule_persona_reply(
            bot=mock_bot,
            board_id="b",
            target_post_num=777,
            context_text="киберчед ответь на этот пост",
            stream="ru",
            is_admin_trigger=True
        )

        # Must abort and NOT construct or execute NewPostProcessor
        assert mock_processor_cls.call_count == 0


class TestAnchorBotVoiceSynthesis:
    """Tests that anchor_bot fires strictly voice messages and aborts if TTS fails."""

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("anchor_bot.generate_anchor_reply", new_callable=AsyncMock)
    @patch("anchor_bot.asyncio.sleep", new_callable=AsyncMock)
    async def test_anchor_bot_voice_success(self, mock_sleep, mock_gen_reply, mock_synth):
        import anchor_bot
        mock_bot = AsyncMock()
        mock_gen_reply.return_value = "Завалите ебальники, сычи."
        mock_synth.return_value = (b"CYBERCHAD_VOICE_BYTES_ANCHOR", CYBERCHAD_PRESETS["classic"])

        with patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_process:
            res = await anchor_bot.fire_anchor_post(
                bot=mock_bot,
                board_id="b",
                stream="ru",
                recent_messages=["тест"]
            )
            assert res is True
            assert mock_process.call_count == 1
            params = mock_process.call_args[0][0]
            assert params.content["type"] == "voice"
            assert params.content["voice_bytes"] == b"CYBERCHAD_VOICE_BYTES_ANCHOR"
            from common.persona_roster import PERSONA_ROSTER
            expected_captions = {p.caption for p in PERSONA_ROSTER.values()}
            assert params.content["caption"] in expected_captions
            assert params.content["persona_id"] in PERSONA_ROSTER
            assert "<tg-spoiler>" not in params.content["caption"]
            assert params.content["is_cyberchad"] is True
            assert params.content["is_anchor"] is True

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("anchor_bot.generate_anchor_reply", new_callable=AsyncMock)
    @patch("anchor_bot.asyncio.sleep", new_callable=AsyncMock)
    async def test_anchor_bot_aborts_on_tts_failure(self, mock_sleep, mock_gen_reply, mock_synth):
        import anchor_bot
        mock_bot = AsyncMock()
        mock_gen_reply.return_value = "Завалите ебальники, сычи."
        mock_synth.return_value = None  # Failed TTS

        with patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_process:
            res = await anchor_bot.fire_anchor_post(
                bot=mock_bot,
                board_id="b",
                stream="ru",
                recent_messages=["тест"]
            )
            assert res is False
            assert mock_process.call_count == 0


class TestCyberchadMoodFlavors:
    """Tests for Cyberchad dynamic mood flavor registry, anti-repeat rotation, and context injection."""

    def test_mood_flavors_registry_validity(self):
        assert len(CHAD_MOOD_FLAVORS) >= 5
        expected_moods = {
            "cold_scalpel", "dark_ironist", "street_brawler", "fed_up_bouncer",
            "sarcastic_snob", "hell_fact_checker", "bored_alpha", "philosophical_nihilist",
        }
        assert expected_moods.issubset(set(CHAD_MOOD_FLAVORS.keys()))
        # Ensure stale/identity-bleeding moods stay removed
        assert "schizo_paranoid" not in CHAD_MOOD_FLAVORS
        assert "condescending_patron" not in CHAD_MOOD_FLAVORS

        for mood_id, data in CHAD_MOOD_FLAVORS.items():
            assert data["id"] == mood_id
            assert len(data["title"]) > 2
            assert len(data["description"]) > 10
            assert len(data["prompt_instruction"]) > 20
            assert len(data["thought_prompt"]) > 10

        # Verify amulet moods registries
        assert len(CHAD_AMULET_ADORATION_MOODS) >= 4
        assert len(CHAD_AMULET_DEFENSE_MOODS) >= 4
        for data in CHAD_AMULET_ADORATION_MOODS.values():
            assert len(data["prompt_instruction"]) > 20
        for data in CHAD_AMULET_DEFENSE_MOODS.values():
            assert len(data["prompt_instruction"]) > 20

    def test_select_cyberchad_amulet_mood(self):
        m_ad1 = select_cyberchad_amulet_mood(board_id="b", mode="adoration")
        m_ad2 = select_cyberchad_amulet_mood(board_id="b", mode="adoration")
        assert m_ad1["id"] != m_ad2["id"]

        m_def1 = select_cyberchad_amulet_mood(board_id="b", mode="defense")
        m_def2 = select_cyberchad_amulet_mood(board_id="b", mode="defense")
        assert m_def1["id"] != m_def2["id"]

    def test_select_cyberchad_mood_anti_repeat(self):
        # 1st call picks any mood
        m1 = select_cyberchad_mood(board_id="test_board")
        # 2nd call must NOT be m1
        m2 = select_cyberchad_mood(board_id="test_board")
        assert m2["id"] != m1["id"]
        # 3rd call must NOT be m1 or m2
        m3 = select_cyberchad_mood(board_id="test_board")
        assert m3["id"] not in (m1["id"], m2["id"])

    def test_select_cyberchad_mood_override(self):
        m = select_cyberchad_mood(board_id="b", mood_override="bored_alpha")
        assert m["id"] == "bored_alpha"
        assert m["title"] == "Усталое пресыщение"

    def test_select_cyberchad_mood_context_bias(self):
        # Test whining text triggers cold_scalpel or bored_alpha
        whining_text = "почему меня все обижают, за что разбаньте пожалуйста плачу"
        results = [select_cyberchad_mood(board_id=f"bias_test_{i}", target_text=whining_text)["id"] for i in range(20)]
        assert any(r in ("cold_scalpel", "bored_alpha") for r in results)

        # Conspiracy text must NOT bleed bunker_schizo into Cyberchad moods
        conspiracy_text = "масоны и санитары ставят опыты 5g чипы слежка госдеп"
        results_consp = [select_cyberchad_mood(board_id=f"bias_schizo_{i}", target_text=conspiracy_text)["id"] for i in range(20)]
        assert "schizo_paranoid" not in results_consp

    @pytest.mark.asyncio
    async def test_build_cyberchad_context_with_mood_injection(self):
        shared_state.messages_storage[200] = {
            "post_num": 200,
            "board_id": "b",
            "author_id": 555,
            "content": {"type": "text", "text": "какой смысл в этом чате"}
        }

        context = await build_cyberchad_context(
            board_id="b",
            target_post_num=200,
            author_id=555,
            limit_board=5,
            mood_flavor="philosophical_nihilist"
        )

        # Verify Block 0 with mood is injected (Wave 11: scrubbed old 'ТОКСИЧНЫЙ' label)
        assert "=== [БЛОК 0: ТВОЁ ТЕКУЩЕЕ НАСТРОЕНИЕ (ЭМОЦИОНАЛЬНЫЙ ФОКУС):" in context
        assert "ХОЛОДНЫЙ НИГИЛИЗМ" in context
        # Verify subsequent blocks 1-5 remain intact
        assert "=== [БЛОК 1: ЦЕЛЕВОЕ СООБЩЕНИЕ ДЛЯ ОТВЕТА (ЦЕЛЬ)] ===" in context
        assert "какой смысл в этом чате" in context

    @pytest.mark.asyncio
    async def test_build_cyberchad_context_include_mood_false(self):
        shared_state.messages_storage[201] = {
            "post_num": 201,
            "board_id": "b",
            "author_id": 555,
            "content": {"type": "text", "text": "просто тестовый пост"}
        }

        context = await build_cyberchad_context(
            board_id="b",
            target_post_num=201,
            author_id=555,
            limit_board=5,
            include_mood=False
        )

        # Verify Block 0 is omitted when include_mood=False
        assert "=== [БЛОК 0:" not in context
        assert "=== [БЛОК 1: ЦЕЛЕВОЕ СООБЩЕНИЕ ДЛЯ ОТВЕТА (ЦЕЛЬ)] ===" in context

