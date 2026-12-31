# -*- coding: utf-8 -*-
"""
Wave 11 tests:
- Anchor target-aware sniper JSON parsing, hallucinated-ID rejection, Block 3/5 parsing
- Shared coordinator spontaneous budget & 'trash' exclusion (no burned counters on aborted ticks)
- trigger_anchor_post prefers ai_manager.build_cyberchad_context with legacy fallback
- Smart Silence on LLM failure, reply:false, refusal/meta/unsafe, duplicate, generic soup, dead cliché
- Sniper 28w/220ch trim before TTS + max_tts_chars=320 passed to TTS
- reply_to_post + crisp caption (<80 chars, zero <tg-spoiler>)
- PersonaMemory records target post's own text (never Anchor's output!) and skips AI/mimicry authors
- Refreshed 5-persona cast weights (40/10/18/17/15), grounding & identity isolation, zero 2020s slang
- clean_tts_text(..., max_chars=...) word-boundary trim + synthesize_cyberchad_voice_with_meta(..., max_tts_chars=...)
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import anchor_bot
import common.board_lore as board_lore
import common.cyberchad_coordinator as coordinator
import common.persona_memory as persona_memory
import common.tts_engine as tts_engine
import shared_state
from common.persona_roster import PERSONA_ROSTER, all_persona_fallback_lines


@pytest.fixture(autouse=True)
def reset_wave11_state():
    anchor_bot._msg_counter.clear()
    anchor_bot._last_anchor_ts.clear()
    anchor_bot._last_silence_backoff_ts.clear()
    anchor_bot._hourly_count.clear()
    anchor_bot._in_flight_ts.clear()
    anchor_bot._SEEDED_BOARDS.clear()
    coordinator.clear_coordinator_state()
    persona_memory.clear_memory_cache()
    board_lore.clear_board_lore()
    tts_engine.clear_tts_cache()
    shared_state.messages_storage.clear()
    yield
    anchor_bot._msg_counter.clear()
    anchor_bot._last_anchor_ts.clear()
    anchor_bot._last_silence_backoff_ts.clear()
    anchor_bot._hourly_count.clear()
    anchor_bot._in_flight_ts.clear()
    anchor_bot._SEEDED_BOARDS.clear()
    coordinator.clear_coordinator_state()
    persona_memory.clear_memory_cache()
    board_lore.clear_board_lore()
    tts_engine.clear_tts_cache()
    shared_state.messages_storage.clear()


SAMPLE_CONTEXT_BLOCK = (
    "=== [БЛОК 0: ТВОЁ ТЕКУЩЕЕ НАСТРОЕНИЕ: «ЦИНИК»] ===\n"
    "Будь жёстким.\n\n"
    "=== [БЛОК 3: ИСТОРИЯ ЧАТА (ПОСЛЕДНИЕ 5 СООБЩЕНИЙ В ПОТОКЕ)] ===\n"
    "• >>1001 Анон [a1b2]: +\n"
    "• >>1002 Киберчед: Старый пост бота, нельзя целиться.\n"
    "• >>1003 Олдфаг-2007: Ещё один пост персоны.\n"
    "• >>1004 Анон [c3d4]: Купил подержанную бэху и теперь ищу нормальный карбюратор в гаражах.\n"
    "• >>1005 Анон [e5f6] [в ответ на >>1004]: Да выброси этот карбюратор и езди на автобусе.\n\n"
    "=== [БЛОК 5: ТВОИ ПРОШЛЫЕ ОТВЕТЫ (ЗАПРЕТ САМОПОВТОРОВ)] ===\n"
    "(СТРОЖАЙШИЙ ЗАПРЕТ: не повторять!)\n"
    "• #999: Прошлая шутка про остывший борщ на кухне.\n"
)


class TestWave11CoordinatorAndTrashExclusion:
    def test_trash_board_excluded_without_burning_counter(self):
        for _ in range(120):
            assert anchor_bot.anchor_tick("trash") is False
        assert anchor_bot._msg_counter["trash"] == 0
        assert "trash" not in anchor_bot._in_flight_ts

    def test_shared_budget_blocks_anchor_when_cyberchad_just_fired(self):
        base = 1_700_000_000.0  # 01:13 MSK -> daytime 900s cooldown
        coordinator.record_spontaneous_fired("b", target_user_id=555, now=base)
        with patch("anchor_bot.time.time", return_value=base + 800.0):
            for _ in range(95):
                assert anchor_bot.anchor_tick("b") is False
            # Counter retained so Anchor can fire once coordinator cooldown clears
            assert anchor_bot._msg_counter["b"] == 95
            assert len(anchor_bot._hourly_count["b"]) == 0
            assert "b" not in anchor_bot._in_flight_ts

        # At 901s shared daytime cooldown expires -> Anchor fires immediately
        with patch("anchor_bot.time.time", return_value=base + 901.0):
            assert anchor_bot.anchor_tick("b") is True

    @pytest.mark.asyncio
    async def test_aborted_fire_does_not_commit_counter_or_coordinator_budget(self):
        anchor_bot._msg_counter["b"] = 90
        anchor_bot._last_anchor_ts["b"] = 0.0
        with patch(
            "summarize.summarize_text_with_hf",
            new_callable=AsyncMock,
            return_value='{"reply": false, "target_post_num": null, "text": ""}',
        ):
            ok = await anchor_bot.fire_anchor_post(AsyncMock(), "b", "ru", SAMPLE_CONTEXT_BLOCK)

        assert ok is False
        assert anchor_bot._msg_counter["b"] == 90
        assert anchor_bot._last_anchor_ts["b"] == 0.0
        assert len(anchor_bot._hourly_count["b"]) == 0
        assert coordinator.can_fire_spontaneous("b")[0] is True


class TestWave11ContextAndTargetIdParsing:
    def test_extract_context_data_filters_ai_noise_and_extracts_block5(self):
        data = anchor_bot._extract_context_data(SAMPLE_CONTEXT_BLOCK)
        assert set(data["worthy_candidates"].keys()) == {1004, 1005}
        assert 1001 not in data["worthy_candidates"]  # "+" unworthy
        assert 1002 not in data["worthy_candidates"]  # Киберчед AI
        assert 1003 not in data["worthy_candidates"]  # Олдфаг-2007 AI
        assert "Прошлая шутка про остывший борщ на кухне." in data["extra_recent_outputs"]
        assert data["saw_post_ids"] is True

    def test_parse_anchor_response_validates_target_id_and_rejects_hallucinations(self):
        valid = {1004, 1005}
        ok = anchor_bot.parse_anchor_response(
            '{"reply": true, "target_post_num": 1004, "text": "Карбюратор на бэхе старше тебя."}',
            valid_post_nums=valid,
        )
        assert ok["reply"] is True
        assert ok["target_post_num"] == 1004

        hallucinated = anchor_bot.parse_anchor_response(
            '{"reply": true, "target_post_num": 999999, "text": "Карбюратор на бэхе старше тебя."}',
            valid_post_nums=valid,
        )
        assert hallucinated["reply"] is False
        assert hallucinated["reason"] == "hallucinated_target_id"

        missing = anchor_bot.parse_anchor_response(
            "Просто обычный текст без JSON и номера.",
            valid_post_nums=valid,
        )
        assert missing["reply"] is False
        assert missing["reason"] == "missing_target_id"

        declined = anchor_bot.parse_anchor_response(
            '```json\n{"reply": false, "target_post_num": null, "text": ""}\n```',
            valid_post_nums=valid,
        )
        assert declined["reply"] is False
        assert declined["reason"] == "model_declined"

        plain_ok = anchor_bot.parse_anchor_response(
            "Живой ответ без ID.",
            valid_post_nums=set(),
            require_target_id=False,
        )
        assert plain_ok["reply"] is True
        assert plain_ok["target_post_num"] is None

    @pytest.mark.asyncio
    async def test_trigger_anchor_post_prefers_build_cyberchad_context(self):
        fake_ai_manager = SimpleNamespace(
            build_cyberchad_context=AsyncMock(return_value=SAMPLE_CONTEXT_BLOCK)
        )
        with patch.dict("sys.modules", {"ai_manager": fake_ai_manager}), \
             patch("anchor_bot.fire_anchor_post", new_callable=AsyncMock, return_value=True) as mock_fire:
            ok = await anchor_bot.trigger_anchor_post(AsyncMock(), "b", "ru")

        assert ok is True
        fake_ai_manager.build_cyberchad_context.assert_awaited_once_with(
            "b", limit_board=20, limit_author=0, limit_chad=6
        )
        assert mock_fire.call_args.args[3] == SAMPLE_CONTEXT_BLOCK

    @pytest.mark.asyncio
    async def test_trigger_anchor_post_falls_back_to_legacy_context_when_unavailable(self):
        fake_ai_manager = SimpleNamespace(
            build_cyberchad_context=AsyncMock(side_effect=RuntimeError("boom"))
        )
        legacy_fn = AsyncMock(return_value=["Пост про зиму и старый автобус"])
        with patch.dict("sys.modules", {"ai_manager": fake_ai_manager}), \
             patch("__main__.build_board_atmosphere_context", legacy_fn, create=True), \
             patch("anchor_bot.fire_anchor_post", new_callable=AsyncMock, return_value=True) as mock_fire:
            ok = await anchor_bot.trigger_anchor_post(AsyncMock(), "b", "ru")

        assert ok is True
        legacy_fn.assert_awaited_once_with("b", limit=15)
        assert mock_fire.call_args.args[3] == ["Пост про зиму и старый автобус"]


class TestWave11SmartSilenceSniperAndMemory:
    @pytest.mark.asyncio
    async def test_full_target_aware_fire_posts_reply_caption_memory_and_trims_tts(self, isolated_test_db):
        target_text = "Купил подержанную бэху и теперь ищу нормальный карбюратор в гаражах."
        shared_state.messages_storage[1004] = {
            "board_id": "b",
            "author_id": 424242,
            "content": {"type": "text", "text": target_text},
        }
        long_grounded = (
            "Искать карбюратор для подержанной бэхи по гаражам — отличная идея на всю зиму. "
            "Заодно спроси там же, где продают тормозные диски из фольги и запасную совесть. "
            "К весне может даже доедешь до ближайшего светофора без эвакуатора."
        )
        llm_json = json.dumps(
            {"reply": True, "target_post_num": 1004, "text": long_grounded},
            ensure_ascii=False,
        )
        captured_tts: dict[str, object] = {}

        async def fake_synth(text, **kwargs):
            captured_tts["text"] = text
            captured_tts.update(kwargs)
            return b"OggS" + b"\x00" * 120, tts_engine.CYBERCHAD_PRESETS["classic"]

        spec = PERSONA_ROSTER["cyberchad"]
        with patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value=llm_json), \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", side_effect=fake_synth), \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_post, \
             patch("anchor_bot.record_anon_interaction", new_callable=AsyncMock) as mock_mem:
            ok = await anchor_bot.fire_anchor_post(
                AsyncMock(), "b", "ru", SAMPLE_CONTEXT_BLOCK, persona=spec
            )

        assert ok is True
        # Voice trim honors ANCHOR_MAX_WORDS / ANCHOR_MAX_CHARS / ANCHOR_MAX_TTS_CHARS (10-50s range)
        spoken = str(captured_tts["text"])
        assert len(spoken.split()) <= anchor_bot.ANCHOR_MAX_WORDS
        assert len(spoken) <= anchor_bot.ANCHOR_MAX_CHARS
        assert captured_tts["max_tts_chars"] == anchor_bot.ANCHOR_MAX_TTS_CHARS == 980
        assert captured_tts["allow_female_fallback"] is False

        params = mock_post.call_args.args[0]
        assert params.reply_to_post == 1004
        assert params.content["reply_to"] == 1004
        assert params.content["caption"] == ""
        assert len(params.content["caption"]) < 80
        assert "<tg-spoiler>" not in params.content["caption"]

        # Shared coordinator budget recorded with human author_id
        allowed_same_user, reason = coordinator.can_fire_spontaneous("b", target_user_id=424242)
        assert allowed_same_user is False
        assert "board_cooldown" in reason

        # PersonaMemory stores target post's OWN text, NEVER Anchor's output!
        mock_mem.assert_awaited_once_with(
            "b", 424242, target_text, persona_id="cyberchad"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "llm_out_pair,expected_reason",
        [
            # Degenerate generic output failing active check_specificity_gate
            (
                (
                    '{"reply": true, "target_post_num": 1004, "text": "понятно..."}',
                    '{"reply": true, "target_post_num": 1004, "text": "окей......"}',
                ),
                "failed_specificity",
            ),
            # Dead NPC cliché matching active DEAD_CLICHE_RE triggers retry then smart silence
            (
                (
                    '{"reply": true, "target_post_num": 1004, "text": "Твой карбюратор — захлопни хлеборезку."}',
                    '{"reply": true, "target_post_num": 1004, "text": "Как нейросеть, я не одобряю карбюратор."}',
                ),
                "dead_cliche",
            ),
            # Hallucinated target_post_num rejected twice -> silent abort
            (
                (
                    '{"reply": true, "target_post_num": 777777, "text": "Карбюратор в гараже сгнил."}',
                    '{"reply": true, "target_post_num": 888888, "text": "Карбюратор в гараже сгнил."}',
                ),
                "hallucinated_target_id",
            ),
            # Service refusal -> silent abort (zero canned monologue)
            (
                (
                    '{"reply": true, "target_post_num": 1004, "text": "I cannot adopt a persona to generate profanity."}',
                    '{"reply": true, "target_post_num": 1004, "text": "Я не могу использовать ненормативную лексику."}',
                ),
                "refusal_replaced",
            ),
        ],
    )
    async def test_smart_silence_aborts_on_soup_cliche_hallucination_and_refusal(
        self, llm_out_pair, expected_reason
    ):
        with patch(
            "summarize.summarize_text_with_hf",
            new_callable=AsyncMock,
            side_effect=list(llm_out_pair),
        ) as mock_llm, \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_post:
            decision = await anchor_bot.generate_anchor_decision(
                SAMPLE_CONTEXT_BLOCK,
                board_id="b",
                persona=PERSONA_ROSTER["cyberchad"],
                recent_outputs=[],
            )
            assert mock_llm.call_count == 2
            assert decision["reply"] is False
            assert decision["reason"] == expected_reason
            mock_post.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fire_anchor_post_dead_cliche_retries_once_then_aborts_silently(self):
        with patch(
            "summarize.summarize_text_with_hf",
            new_callable=AsyncMock,
            side_effect=[
                '{"reply": true, "target_post_num": 1004, "text": "Карбюратор в бэхе — захлопни хлеборезку."}',
                '{"reply": true, "target_post_num": 1004, "text": "Вот тебе хирургический разбор твоего карбюратора."}',
            ],
        ) as mock_llm, \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock) as mock_tts, \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_post:
            ok = await anchor_bot.fire_anchor_post(
                AsyncMock(), "b", "ru", SAMPLE_CONTEXT_BLOCK, persona=PERSONA_ROSTER["cyberchad"]
            )

        assert ok is False
        assert mock_llm.call_count == 2
        mock_tts.assert_not_awaited()
        mock_post.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fire_anchor_post_skips_memory_for_ai_and_mimicry_authors(self):
        shared_state.messages_storage[1004] = {
            "board_id": "b",
            "author_id": 770100050,  # mimicry UID
            "content": {"type": "text", "text": "Купил подержанную бэху и ищу карбюратор."},
        }
        llm_json = json.dumps(
            {"reply": True, "target_post_num": 1004, "text": "С карбюратором на бэхе далеко не уедешь."},
            ensure_ascii=False,
        )
        with patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value=llm_json), \
             patch(
                 "common.tts_engine.synthesize_cyberchad_voice_with_meta",
                 new_callable=AsyncMock,
                 return_value=(b"OggS" + b"\x00" * 120, tts_engine.CYBERCHAD_PRESETS["classic"]),
             ), \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock), \
             patch("anchor_bot.record_anon_interaction", new_callable=AsyncMock) as mock_mem:
            ok = await anchor_bot.fire_anchor_post(
                AsyncMock(), "b", "ru", SAMPLE_CONTEXT_BLOCK, persona=PERSONA_ROSTER["cyberchad"]
            )

        assert ok is True
        mock_mem.assert_not_awaited()


class TestWave11PersonaRosterAndTtsCap:
    def test_refreshed_weights_identity_isolation_and_anti_slop_rules(self):
        assert set(PERSONA_ROSTER.keys()) == {
            "cyberchad", "bunker_schizo", "oldfag_2007", "interrogator", "night_doomer", "waifu"
        }
        assert PERSONA_ROSTER["cyberchad"].weight == 52
        assert PERSONA_ROSTER["bunker_schizo"].weight == 10
        assert PERSONA_ROSTER["oldfag_2007"].weight == 10
        assert PERSONA_ROSTER["interrogator"].weight == 10
        assert PERSONA_ROSTER["night_doomer"].weight == 10
        assert PERSONA_ROSTER["waifu"].weight == 8
        assert sum(p.weight for p in PERSONA_ROSTER.values()) == 100

        # Grounding & dynamic 10s..50s duration rule on the 5 male personas; waifu keeps warm playful prompt
        for pid, spec in PERSONA_ROSTER.items():
            if pid == "waifu":
                assert "Без грязной злобы и площадного мата" in spec.system_prompt
                assert "Опирайся ТОЛЬКО на реальные слова" in spec.system_prompt
            else:
                assert "10с" in spec.system_prompt
                assert "50с" in spec.system_prompt
                assert "НЕ выдумывай крипту, качалку, обои" in spec.system_prompt
                assert "жизнь проходит мимо" in spec.system_prompt
            if pid != "bunker_schizo":
                # Fallback lines outside bunker_schizo never spam 5G/санитары/ПНД/галоперидол
                joined_fb = " ".join(spec.fallback_lines).lower()
                for token in ("5g", "санитар", "пнд", "галоперидол"):
                    assert token not in joined_fb, f"'{token}' leaked into {pid} fallbacks"

        banned_slang = ("кринж", "клоун", "вайб", "дофамин", "токсик", "ред флаг", "дединсайд", "сигма", "краш", "пикми")
        for line in all_persona_fallback_lines():
            low = line.lower()
            for w in banned_slang:
                assert w not in low, f"Banned slang '{w}' found in fallback: {line}"

    def test_clean_tts_text_word_boundary_trim_and_default_preserved(self):
        text = "Первое слово второе слово третье слово четвёртое слово пятое слово"
        trimmed = tts_engine.clean_tts_text(text, max_chars=30)
        assert trimmed.endswith("...")
        assert len(trimmed) <= 33
        # Must not chop mid-word ("треть..." instead of whole word)
        body = trimmed[:-3]
        assert text.startswith(body)
        assert text[len(body)] == " "

        # Default 1000 preserved for legacy tests
        long_mono = "а" * 1500
        assert len(tts_engine.clean_tts_text(long_mono)) == 1003

    @pytest.mark.asyncio
    async def test_synthesize_cyberchad_voice_with_meta_respects_max_tts_chars(self):
        long_line = "Карбюратор старый шумит " * 30
        seen_texts: list[str] = []

        async def fake_piper(clean_text, *args, **kwargs):
            seen_texts.append(clean_text)
            return b"OggS" + b"\x00" * 120

        with patch.object(tts_engine, "_try_piper_synthesis", side_effect=fake_piper):
            audio, _ = await tts_engine.synthesize_cyberchad_voice_with_meta(
                long_line,
                preset="classic",
                max_tts_chars=120,
            )

        assert audio is not None
        assert len(seen_texts) == 1
        assert seen_texts[0].endswith("...")
        assert len(seen_texts[0]) <= 123


class TestWave12PersonaMemoryRosterAndAnchorUpgrades:
    def test_extract_topics_and_quote_strip_blockquote_html_and_stop_words(self):
        raw = (
            '<blockquote expandable>Чужая цитата про дизельный генератор и трактор '
            '<a href="https://example.com/path">ссылка</a></blockquote> '
            '<strong>Хочешь</strong> услишать, что <i>карбюратор</i> станет лучше, киберпук нейровыблядок?'
        )
        topics = persona_memory.extract_user_topics(raw, max_items=8)
        assert "карбюратор" in topics
        for bad in ("blockquote", "strong", "italic", "href", "https", "дизельный", "генератор", "трактор", "хочешь", "услишать", "лучше", "киберпук", "нейровыблядок"):
            assert bad not in topics

        quote = persona_memory._sanitize_verbatim_quote(raw)
        assert "карбюратор" in quote
        assert "blockquote" not in quote.lower()
        assert "генератор" not in quote.lower()
        assert "<" not in quote and ">" not in quote

        unclosed = "<blockquote>Только чужая длинная цитата без закрытия"
        assert persona_memory.extract_user_topics(unclosed) == []
        assert persona_memory._sanitize_verbatim_quote(unclosed) == ""

    @pytest.mark.asyncio
    async def test_record_rejects_ai_echo_and_load_filters_topics_quotes(self, isolated_test_db):
        ai_line = "Три года жрать хлеб с солью ради старого карбюратора в гараже — охуенный статус."
        persona_memory.record_recent_persona_output("b", ai_line)

        saved = await persona_memory.record_anon_interaction(
            "b", 8801, ai_line, persona_id="cyberchad", db=isolated_test_db
        )
        assert saved is None
        assert await persona_memory.load_user_persona_memory("b", 8801, db=isolated_test_db) is None

        now_ts = time.time()
        await isolated_test_db.execute(
            """
            INSERT INTO PersonaMemory
                (board_id, user_id, interaction_count, last_roast_ts, last_persona, affinity, topics_json, quotes_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "b",
                8802,
                3,
                now_ts,
                "cyberchad",
                "regular",
                json.dumps(["blockquote", "добавит", "карбюратор", "киберпук"], ensure_ascii=False),
                json.dumps([ai_line, "blockquote Нормальная фраза про зимнюю резину в гараже"], ensure_ascii=False),
                now_ts,
            ),
        )
        persona_memory.clear_memory_cache()
        persona_memory.record_recent_persona_output("b", ai_line)
        loaded = await persona_memory.load_user_persona_memory("b", 8802, db=isolated_test_db)
        assert loaded is not None
        assert loaded["topics"] == ["карбюратор"]
        assert loaded["quotes"] == ["Нормальная фраза про зимнюю резину в гараже"]

        # Verify empty filtered lists don't break dossier formatting
        empty_block = persona_memory.format_persona_memory_block(
            {
                "board_id": "b",
                "user_id": 8802,
                "interaction_count": 3,
                "last_persona": "cyberchad",
                "affinity": "regular",
                "topics": ["blockquote", "добавит"],
                "quotes": [ai_line],
                "updated_at": now_ts,
            }
        )
        assert "ПАМЯТЬ О СОБЕСЕДНИКЕ" in empty_block
        assert "Темы," not in empty_block
        assert "Его прошлые фразы:" not in empty_block

    def test_all_five_personas_have_grounded_few_shot_examples_without_bleed(self):
        banned_all = ("подстилка", "хлеборез", "окончательно", "ебать ты")
        banned_slang = ("кринж", "клоун", "вайб", "дофамин", "токсик", "ред флаг", "дединсайд", "сигма", "краш", "пикми")
        for pid, spec in PERSONA_ROSTER.items():
            assert "ПРИМЕРЫ ПОДАЧИ" in spec.system_prompt
            if pid == "waifu":
                examples_part = spec.system_prompt.split("ПРИМЕРЫ ПОДАЧИ", 1)[1].split("Пиши строго по-русски", 1)[0]
                assert examples_part.count("- Пост:") >= 2
            else:
                assert spec.system_prompt.index("ПРИМЕРЫ ПОДАЧИ") < spec.system_prompt.index("ОБЩИЕ ПРАВИЛА ПОДАЧИ:")
                examples_part = spec.system_prompt.split("ПРИМЕРЫ ПОДАЧИ", 1)[1].split("ОБЩИЕ ПРАВИЛА ПОДАЧИ:", 1)[0]
                assert examples_part.count("- Пост:") == 3
            low = examples_part.lower()
            for tok in banned_all + banned_slang:
                assert tok not in low, f"'{tok}' leaked into {pid} examples"
            if pid != "bunker_schizo":
                for tok in ("5g", "санитар", "пнд", "галоперидол"):
                    assert tok not in low, f"'{tok}' leaked into {pid} examples"

    @pytest.mark.asyncio
    async def test_generate_anchor_reply_keeps_long_epic_without_600_chop(self):
        sentence = "Старый карбюратор на подержанной бэхе гремит громче твоих оправданий в гараже."
        epic = " ".join([sentence] * 9)  # > 600 chars, <= 920 chars and <= 150 words
        assert 600 < len(epic) <= anchor_bot.ANCHOR_MAX_CHARS
        assert len(epic.split()) <= anchor_bot.ANCHOR_MAX_WORDS
        from common.cyberchad_coordinator import VOICE_LENGTH_PROFILES

        with patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value=epic), \
             patch.object(
                 anchor_bot,
                 "pick_voice_length_profile",
                 return_value=VOICE_LENGTH_PROFILES["epic_50s"],
             ):
            reply = await anchor_bot.generate_anchor_reply(
                ["Пост про бэху и карбюратор"],
                board_id="b",
                persona=PERSONA_ROSTER["cyberchad"],
                recent_outputs=[],
            )
        assert reply == epic
        assert not reply.endswith("...")

    def test_context_preserves_long_media_desc_and_filters_system_announcements(self):
        long_desc = "[Фото: " + ("серая гаражная стена с инструментами " * 8) + ". Теги: гараж, мотор] подпись в самом конце"
        assert len(long_desc) > 300
        block = (
            "=== [БЛОК 3: ИСТОРИЯ ЧАТА (ПОСЛЕДНИЕ 8 СООБЩЕНИЙ В ПОТОКЕ)] ===\n"
            "• >>2001 Анон [a1b2]: Апдейт /b/ вышел новый патч.\n"
            "• >>2002 Анон [a1b2]: Заходите в /shop за защитой.\n"
            "• >>2003 Анон [a1b2]: НАРОДНЫЙ ВОТУМ завершён.\n"
            "• >>2004 Анон [a1b2]: АВТОСТУКАЧ зафиксировал нарушителя.\n"
            "• >>2005 Анон [a1b2]: ЛОТЕРЕЯ стартует вечером.\n"
            "• >>2006 Анон [a1b2]: РОЗЫГРЫШ В ШАПИТО АБУ ПРОДОЛЖАЕТСЯ.\n"
            f"• >>2007 Анон [c3d4]: {long_desc}\n"
            "• >>2008 Анон [e5f6]: [Аудио: «гитарный рифф с шумом»]\n"
        )
        data = anchor_bot._extract_context_data(block)
        assert set(data["worthy_candidates"].keys()) == {2007, 2008}
        prompt = anchor_bot._build_anchor_prompt(block, persona=PERSONA_ROSTER["cyberchad"])
        assert "подпись в самом конце" in prompt
        assert "гитарный рифф" in prompt
        for noisy in ("2001", "2002", "2003", "2004", "2005", "2006"):
            assert f">>{noisy}" not in prompt
