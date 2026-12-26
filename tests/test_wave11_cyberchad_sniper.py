# -*- coding: utf-8 -*-
"""
Wave 11 Worker 1 tests:
- Canonical AI author check (kills '"киберчед" in str(c_dict)' false positives & self-reply loops)
- Direct reply decoupled from 600s uninvited roast cooldown
- Shared spontaneous budget + Smart Silence on ALL uninvited shots (failure/reply=False/refusal/unsafe/dead cliche/specificity)
- Stale clock fix after asyncio.sleep & 45-90s spontaneous pacing
- 4-9s sniper voice length cap (28w/220c uninvited, 38w/280c direct/defense/adoration, voice/music TTS)
- build_cyberchad_context: target t_fid outside 55-row window, media_group albums, Block 5 board_id scoping, Board Lore before Block 1
- Voice-note roast pre-checks (opt-out, cooldown, burst cap) BEFORE Gemini + PersonaMemory on voice/music roasts (never AI text)
- Owner feedback: fresh CHAD_MOOD_FLAVORS, GROUNDING LOCK, 'пока'-skeleton ban, rewritten content-first voice prompts, dead-cliche abort
"""
from __future__ import annotations

import io
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import ai_manager
import shared_state
from common.board_lore import clear_board_lore, record_lore_event
from common.cyberchad_coordinator import (
    can_fire_spontaneous,
    can_fire_voice_roast,
    clear_coordinator_state,
    record_spontaneous_fired,
    record_voice_roast_fired,
)
from common.cyberchad_guard import clear_guard_state
from common.persona_memory import clear_memory_cache, load_user_persona_memory
from common.tts_engine import CYBERCHAD_PRESETS


@pytest.fixture(autouse=True)
def reset_wave11_state():
    ai_manager._BOARD_FIGHT_TRACKER.clear()
    ai_manager._LAST_SPONTANEOUS_CYBERCHAD_INTERVENTION.clear()
    ai_manager._LAST_DIRECT_ROAST_USER_TS.clear()
    ai_manager._LAST_REJECT_USER_TS.clear()
    ai_manager._LAST_CHAD_POST_TS.clear()
    ai_manager._LAST_USER_ROAST_TS.clear()
    ai_manager._RECENT_CYBERCHAD_OUTPUTS.clear()
    ai_manager._ACTIVE_CHAD_BOARDS.clear()
    ai_manager._ROAST_IN_FLIGHT.clear()
    ai_manager._RECENT_CHAD_MOODS.clear()
    ai_manager._MEDIA_DESC_CACHE.clear()
    ai_manager._music_roast_user_times.clear()
    ai_manager._music_roast_seen_mg.clear()
    ai_manager._music_roast_mg_chunks.clear()
    shared_state._persona_processed_posts.clear()
    shared_state.messages_storage.clear()
    if "b" in shared_state.board_data:
        shared_state.board_data["b"]["user_settings"].clear()
    clear_coordinator_state()
    clear_guard_state()
    clear_board_lore()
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
    ai_manager._ROAST_IN_FLIGHT.clear()
    ai_manager._RECENT_CHAD_MOODS.clear()
    ai_manager._MEDIA_DESC_CACHE.clear()
    ai_manager._music_roast_user_times.clear()
    ai_manager._music_roast_seen_mg.clear()
    ai_manager._music_roast_mg_chunks.clear()
    shared_state._persona_processed_posts.clear()
    shared_state.messages_storage.clear()
    if "b" in shared_state.board_data:
        shared_state.board_data["b"]["user_settings"].clear()
    clear_coordinator_state()
    clear_guard_state()
    clear_board_lore()
    clear_memory_cache()


async def _seed_fight(mock_bot, board_id: str = "b", ts: float = 1_700_000_000.0):
    """Seeds 4 aggressive posts from 2 users without hitting the LLM on the first 3."""
    with patch("time.time", return_value=ts):
        await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
            mock_bot, board_id, 1011, ">>100 спорим про видеокарту и дрова", post_num=101
        )
        await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
            mock_bot, board_id, 1022, ">>101 чухан сам не знаешь про драйверы", post_num=102
        )
        await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
            mock_bot, board_id, 1011, ">>102 уебок читай про видеокарту", post_num=103
        )
        await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
            mock_bot, board_id, 1022, ">>103 говно твоя видеокарта полная", post_num=104
        )


def _make_voice_msg(uid: int = 4401, file_id: str = "vf_w11_1", duration: int = 8) -> MagicMock:
    msg = MagicMock()
    msg.content_type = "voice"
    msg.from_user = MagicMock(id=uid, is_bot=False)
    msg.chat = MagicMock(id=uid)
    msg.is_system_message = False
    msg.caption = None
    msg.message_id = 55
    msg.voice = MagicMock(duration=duration, file_id=file_id, file_size=256)
    msg.video_note = None
    msg.audio = None
    msg.document = None
    msg.media_group_id = None
    return msg


class TestFix1CanonicalAIAuthorCheck:
    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    async def test_reply_to_human_post_mentioning_cyberchad_is_not_direct_summon(
        self, mock_process, mock_sum, mock_synth
    ):
        shared_state.messages_storage[200] = {
            "post_num": 200,
            "board_id": "b",
            "author_id": 3001,
            "content": {"type": "text", "text": "Вчера киберчед опять перебрал с простынёй текста"},
        }
        await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
            AsyncMock(), "b", 3002, "согласен, перегнул немного", post_num=201, reply_to_post=200
        )
        mock_sum.assert_not_called()
        mock_synth.assert_not_called()
        mock_process.assert_not_called()

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    async def test_reply_to_system_newspaper_from_uid0_is_not_direct_summon(
        self, mock_process, mock_sum, mock_synth
    ):
        shared_state.messages_storage[210] = {
            "post_num": 210,
            "board_id": "b",
            "author_id": 0,
            "content": {"type": "text", "is_newspaper": True, "text": "Вестник доски упоминает киберчеда"},
        }
        await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
            AsyncMock(), "b", 3003, "нормальный выпуск сегодня", post_num=211, reply_to_post=210
        )
        mock_sum.assert_not_called()
        mock_process.assert_not_called()

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    async def test_reply_to_real_ai_post_triggers_direct_and_ai_target_blocked(
        self, mock_process, mock_sum, mock_synth
    ):
        shared_state.messages_storage[220] = {
            "post_num": 220,
            "board_id": "b",
            "author_id": 0,
            "content": {"type": "voice", "is_cyberchad": True, "persona_id": "cyberchad", "text": "Слабый аргумент."},
        }
        mock_sum.return_value = json.dumps({"reply": True, "text": "Ну давай по фактам про свой аргумент."})
        mock_synth.return_value = (b"OGG_DIRECT", CYBERCHAD_PRESETS["classic"])

        await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
            AsyncMock(), "b", 3004, "да какой слабый, поясни", post_num=221, reply_to_post=220
        )
        assert mock_sum.call_count == 1
        assert mock_process.call_count == 1

        # Self-reply loop guard: schedule_persona_reply must skip post tagged is_ai_persona/persona_id
        shared_state.messages_storage[222] = {
            "post_num": 222,
            "board_id": "b",
            "author_id": 8888,
            "content": {"type": "voice", "is_ai_persona": True, "persona_id": "unknown_future_persona", "text": "эхо"},
        }
        with patch("ai_manager.NewPostProcessor") as mock_proc:
            await ai_manager.schedule_persona_reply(
                AsyncMock(), "b", 222, "эхо", "ru", is_admin_trigger=True
            )
            mock_proc.assert_not_called()


class TestFix2DecoupledDirectCooldown:
    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    async def test_direct_reply_ignores_600s_roast_cooldown_but_respects_guard(
        self, mock_process, mock_sum, mock_synth
    ):
        t0 = 1_700_000_000.0
        uid = 5001
        shared_state.messages_storage[300] = {
            "post_num": 300,
            "board_id": "b",
            "author_id": 0,
            "content": {"type": "voice", "is_cyberchad": True},
        }
        ai_manager.record_user_roast(uid, now=t0)
        assert ai_manager.is_user_on_roast_cooldown(uid, now=t0 + 60.0) is True

        mock_sum.return_value = json.dumps({"reply": True, "text": "Снова споришь, ну давай разберём."})
        mock_synth.return_value = (b"OGG_OK", CYBERCHAD_PRESETS["classic"])

        with patch("time.time", return_value=t0 + 60.0):
            await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
                AsyncMock(), "b", uid, "киберчед, уточни по теме", post_num=301, reply_to_post=300
            )
        assert mock_sum.call_count == 1
        assert mock_process.call_count == 1

        # Progressive guard still throttles immediate spam (<15s) without calling LLM
        with patch("time.time", return_value=t0 + 64.0):
            await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
                AsyncMock(), "b", uid, "киберчед ответь ещё раз", post_num=302, reply_to_post=300
            )
        assert mock_sum.call_count == 1

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("ai_manager.NewPostProcessor")
    async def test_schedule_persona_reply_dialogue_ignores_600s_cooldown_passive_respects(
        self, mock_proc_cls, mock_sum, mock_synth
    ):
        t0 = 1_700_000_000.0
        uid = 5002
        ai_manager.record_user_roast(uid, now=t0)
        shared_state.messages_storage[310] = {
            "post_num": 310,
            "board_id": "b",
            "author_id": uid,
            "content": {"type": "text", "text": "аргумент про сборку пк на рязани"},
        }
        mock_proc = AsyncMock()
        mock_proc.execute.return_value = 311
        mock_proc_cls.return_value = mock_proc
        mock_sum.return_value = json.dumps({"reply": True, "text": "Сборка на рязани ещё куда ни шло."})
        mock_synth.return_value = (b"OGG_DLG", CYBERCHAD_PRESETS["classic"])

        with patch("time.time", return_value=t0 + 30.0), \
             patch("ai_manager.asyncio.sleep", new_callable=AsyncMock):
            # Passive (is_dialogue=False) blocked by 600s cooldown
            await ai_manager.schedule_persona_reply(
                AsyncMock(), "b", 310, "аргумент про сборку пк на рязани", "ru", is_dialogue=False
            )
            assert mock_sum.call_count == 0

            # Dialogue (is_dialogue=True) allowed despite 600s cooldown
            shared_state._persona_processed_posts.clear()
            await ai_manager.schedule_persona_reply(
                AsyncMock(), "b", 310, "аргумент про сборку пк на рязани", "ru", is_dialogue=True
            )
            assert mock_sum.call_count == 1
            assert mock_proc.execute.await_count == 1


class TestFix3SpontaneousBudgetSmartSilenceAndClock:
    def test_parse_cyberchad_response_allow_fallback_false_aborts(self):
        # Refusal
        refusal_json = json.dumps({"reply": True, "text": "I'm sorry, but I cannot generate abusive content."})
        assert ai_manager.parse_cyberchad_response(refusal_json, allow_fallback=False)["reply"] is False
        assert ai_manager.parse_cyberchad_response(refusal_json, allow_fallback=True)["reply"] is True

        # Unsafe output
        unsafe_json = json.dumps({"reply": True, "text": "Сдохни прямо сейчас, вычислю по айпи."})
        assert ai_manager.parse_cyberchad_response(unsafe_json, allow_fallback=False)["reply"] is False

        # Damaged JSON
        broken = '{"reply": true, "thought": "x", "text": "'
        assert ai_manager.parse_cyberchad_response(broken, allow_fallback=False)["reply"] is False
        assert ai_manager.parse_cyberchad_response(broken, allow_fallback=True)["reply"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_raw", [
        "",
        "Нейронка сдохла 429",
        json.dumps({"reply": False, "text": "", "reason_if_skipped": "скучно"}),
        json.dumps({"reply": True, "text": "I cannot generate profanity."}),
        json.dumps({"reply": True, "text": "Про видеокарту — захлопни хлеборезку."}),
        json.dumps({"reply": True, "text": "понятно..."}),
    ])
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    async def test_uninvited_intervention_smart_silence_zero_fallback(
        self, mock_process, mock_sum, mock_synth, bad_raw
    ):
        mock_sum.return_value = bad_raw
        await _seed_fight(AsyncMock())
        mock_synth.assert_not_called()
        mock_process.assert_not_called()
        assert can_fire_spontaneous("b", 1022, now=1_700_000_000.0)[0] is True

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    async def test_uninvited_intervention_respects_shared_budget_and_records_on_post(
        self, mock_process, mock_sum, mock_synth
    ):
        t0 = 1_700_000_000.0
        # Pre-exhaust shared spontaneous budget on /b/
        record_spontaneous_fired("b", 9999, now=t0 - 100.0)
        mock_sum.return_value = json.dumps({"reply": True, "text": "Твоя видеокарта тянет только блокнот."})
        mock_synth.return_value = (b"OGG_OK", CYBERCHAD_PRESETS["classic"])

        await _seed_fight(AsyncMock(), board_id="b", ts=t0)
        mock_sum.assert_not_called()
        mock_process.assert_not_called()

        # On a fresh board, worthy grounded shot posts & commits shared budget
        await _seed_fight(AsyncMock(), board_id="vg", ts=t0)
        assert mock_sum.call_count == 1
        assert mock_process.call_count == 1
        assert can_fire_spontaneous("vg", 1022, now=t0 + 10.0)[0] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("junk_text", ["+", "https://example.com/pic.jpg", "[фото]", "ок"])
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("ai_manager.asyncio.sleep", new_callable=AsyncMock)
    async def test_schedule_persona_reply_skips_unworthy_before_sleep_and_llm(
        self, mock_sleep, mock_sum, junk_text
    ):
        shared_state.messages_storage[400] = {
            "post_num": 400,
            "board_id": "b",
            "author_id": 6001,
            "content": {"type": "text", "text": junk_text},
        }
        await ai_manager.schedule_persona_reply(
            AsyncMock(), "b", 400, junk_text, "ru", is_dialogue=False
        )
        mock_sleep.assert_not_called()
        mock_sum.assert_not_called()

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("ai_manager.NewPostProcessor")
    async def test_schedule_persona_reply_recomputes_clock_after_sleep_and_uses_45_90s_pacing(
        self, mock_proc_cls, mock_sum, mock_synth, monkeypatch
    ):
        # Run outside pytest shortcut to verify 45..90s delay & post-sleep clock recompute
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        clock = {"t": 1_700_010_000.0}
        slept: list[float] = []

        async def _fake_sleep(sec: float):
            slept.append(sec)
            clock["t"] += sec

        shared_state.messages_storage[410] = {
            "post_num": 410,
            "board_id": "b",
            "author_id": 6010,
            "content": {"type": "text", "text": "обсуждаем новый блок питания на киловатт"},
        }
        mock_proc = AsyncMock()
        mock_proc.execute.return_value = 411
        mock_proc_cls.return_value = mock_proc
        mock_sum.return_value = json.dumps({"reply": True, "text": "Киловаттный блок питания ради браузера — серьёзный запас."})
        mock_synth.return_value = (b"X" * 3000, CYBERCHAD_PRESETS["classic"])

        with patch("time.time", side_effect=lambda: clock["t"]), \
             patch("ai_manager.asyncio.sleep", side_effect=_fake_sleep):
            await ai_manager.schedule_persona_reply(
                AsyncMock(), "b", 410, "обсуждаем новый блок питания на киловатт", "ru", is_dialogue=False
            )

        assert len(slept) == 1
        assert 45.0 <= slept[0] <= 90.0
        # _LAST_CHAD_POST_TS must reflect POST-sleep time, NOT stale pre-sleep clock
        assert ai_manager._LAST_CHAD_POST_TS["b"] >= 1_700_010_000.0 + slept[0]
        assert can_fire_spontaneous("b", 6010, now=clock["t"] + 10.0)[0] is False

    @pytest.mark.asyncio
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("ai_manager.NewPostProcessor")
    async def test_schedule_persona_reply_stale_clock_blocks_if_post_happened_during_sleep(
        self, mock_proc_cls, mock_sum, monkeypatch
    ):
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        clock = {"t": 1_700_020_000.0}

        async def _fake_sleep(sec: float):
            clock["t"] += sec
            # Simulate another spontaneous shot finishing 5s ago
            record_spontaneous_fired("b", 7777, now=clock["t"] - 5.0)

        shared_state.messages_storage[415] = {
            "post_num": 415,
            "board_id": "b",
            "author_id": 6015,
            "content": {"type": "text", "text": "купил новый монитор на триста герц"},
        }
        with patch("time.time", side_effect=lambda: clock["t"]), \
             patch("ai_manager.asyncio.sleep", side_effect=_fake_sleep):
            await ai_manager.schedule_persona_reply(
                AsyncMock(), "b", 415, "купил новый монитор на триста герц", "ru", is_dialogue=False
            )
        mock_sum.assert_not_called()
        mock_proc_cls.assert_not_called()

    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("ai_manager.NewPostProcessor")
    @patch("ai_manager.asyncio.sleep", new_callable=AsyncMock)
    async def test_schedule_persona_reply_dead_cliche_silently_aborted(
        self, _mock_sleep, mock_proc_cls, mock_sum, mock_synth
    ):
        shared_state.messages_storage[420] = {
            "post_num": 420,
            "board_id": "b",
            "author_id": 6020,
            "content": {"type": "text", "text": "спорю про цены на оперативную память"},
        }
        mock_sum.return_value = json.dumps({
            "reply": True,
            "text": "Оперативная память не спасёт, вот тебе хирургический разбор."
        })
        await ai_manager.schedule_persona_reply(
            AsyncMock(), "b", 420, "спорю про цены на оперативную память", "ru", is_dialogue=False
        )
        mock_synth.assert_not_called()
        mock_proc_cls.assert_not_called()


class TestFix4SniperVoiceLengthCap:
    @pytest.mark.asyncio
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    async def test_uninvited_and_direct_voice_text_trimmed(
        self, mock_process, mock_sum, mock_synth
    ):
        from common.cyberchad_coordinator import VOICE_LENGTH_PROFILES

        long_spont = (
            "Твоя видеокарта греется как утюг на дешёвой пасте и сбрасывает частоты. "
            "Ещё и корпус закрытый без единого кулера на вдув, отличная инженерная схема для духовки. "
            "И при этом ты ещё пытаешься спорить о температурах с остальными участниками треда. "
            "А потом удивляешься, почему экран гаснет через десять минут обычной нагрузки."
        )
        mock_sum.return_value = json.dumps({"reply": True, "text": long_spont})
        mock_synth.return_value = (b"OGG_SHORT", CYBERCHAD_PRESETS["classic"])

        with patch("ai_manager.pick_voice_length_profile", return_value=dict(VOICE_LENGTH_PROFILES["short_10s"])):
            await _seed_fight(AsyncMock(), board_id="b", ts=1_700_000_000.0)
        uninvited_tts_text = mock_synth.call_args.args[0]
        assert len(uninvited_tts_text.split()) <= VOICE_LENGTH_PROFILES["short_10s"]["max_words"]
        assert len(uninvited_tts_text) <= VOICE_LENGTH_PROFILES["short_10s"]["max_chars"]

        # Direct call honors picked profile (e.g. medium_22s or epic_50s up to 155w / 950c)
        long_direct = (
            "Ты сначала определись с цифрами, потому что в первом посте называл одну цену. "
            "Потом через пять минут перепрыгнул на совершенно другую версию без единого расчёта. "
            "Такое переобувание на ходу только смешит всех, кто читает ветку с начала. "
            "И ещё требуешь, чтобы с тобой спорили всерьёз после такого выступления. "
        ) * 4
        mock_sum.return_value = json.dumps({"reply": True, "text": long_direct})
        mock_synth.reset_mock()
        with patch("ai_manager.pick_voice_length_profile", return_value=dict(VOICE_LENGTH_PROFILES["epic_50s"])):
            await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
                AsyncMock(), "b", 8100, "киберчед ответь подробно", post_num=500
            )
        direct_tts_text = mock_synth.call_args.args[0]
        assert len(direct_tts_text.split()) <= VOICE_LENGTH_PROFILES["epic_50s"]["max_words"]
        assert len(direct_tts_text) <= VOICE_LENGTH_PROFILES["epic_50s"]["max_chars"]
        assert len(direct_tts_text) < len(long_direct)


class TestFix5ContextBuilderBlindnessAndLore:
    @pytest.mark.asyncio
    async def test_context_loads_target_tfid_and_album_outside_55_window_and_scopes_block5_by_board(
        self, isolated_test_db, monkeypatch
    ):
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        await isolated_test_db.execute(
            """
            CREATE TABLE IF NOT EXISTS FileRegistry (
                file_id TEXT PRIMARY KEY,
                tags TEXT,
                description TEXT
            )
            """
        )
        await isolated_test_db.execute(
            """
            CREATE TABLE IF NOT EXISTS VoiceTranscriptions (
                file_id TEXT PRIMARY KEY,
                transcription TEXT,
                created_at REAL
            )
            """
        )
        await isolated_test_db.execute(
            """
            CREATE TABLE IF NOT EXISTS Posts (
                post_num INTEGER PRIMARY KEY,
                board_id TEXT,
                author_id INTEGER,
                reply_to_post_num INTEGER,
                text_content TEXT,
                content TEXT,
                timestamp REAL
            )
            """
        )
        await isolated_test_db.executemany(
            "INSERT OR REPLACE INTO FileRegistry (file_id, tags, description) VALUES (?, ?, ?)",
            [
                ("album_f1", "кот, стол", "Рыжий кот спит на клавиатуре"),
                ("album_f2", "чай, кружка", "Железная кружка с крепким чаем"),
            ],
        )
        # Seed target post #10 outside 55-row window with media_group album
        album_content = json.dumps({
            "type": "media_group",
            "text": "рабочее место программиста",
            "media": [{"file_id": "album_f1"}, {"file_id": "album_f2"}],
        })
        await isolated_test_db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, reply_to_post_num, text_content, content, timestamp) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (10, "b", 9001, None, "рабочее место программиста", album_content, 1_700_000_000.0),
        )
        # Seed 56 newer posts so post #10 is pushed outside the 55-row recent_board_posts window
        for idx in range(11, 67):
            await isolated_test_db.execute(
                "INSERT INTO Posts (post_num, board_id, author_id, reply_to_post_num, text_content, content, timestamp) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (idx, "b", 9002 + (idx % 3), None, f"тягачи везут пельмени номер {idx}", json.dumps({"text": f"тягачи везут пельмени номер {idx}"}), 1_700_000_000.0 + idx),
            )
        # Seed Block 5 AI posts on /b/ and a second real board (e.g. /vg/ or /int/)
        async with isolated_test_db.execute("SELECT board_id FROM Boards WHERE board_id != 'b' LIMIT 1") as cur:
            _other_row = await cur.fetchone()
        other_board = _other_row[0] if _other_row else "int"
        if not _other_row:
            await isolated_test_db.execute("PRAGMA foreign_keys = OFF")
        await isolated_test_db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, reply_to_post_num, text_content, content, timestamp) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (70, "b", 0, None, "Фраза строго с борды Бэ.", json.dumps({"is_cyberchad": True, "text": "Фраза строго с борды Бэ."}), 1_700_000_100.0),
        )
        await isolated_test_db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, reply_to_post_num, text_content, content, timestamp) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (71, other_board, 0, None, "Секретная фраза с чужой борды ИНТ.", json.dumps({"is_cyberchad": True, "text": "Секретная фраза с чужой борды ИНТ."}), 1_700_000_101.0),
        )
        await isolated_test_db.commit()

        record_lore_event("b", "casino_bust", "Анон слил десять тысяч в рулетке", anon_label="Анон [AAAA]", user_id=9001)

        with patch("common.database.get_pool", new_callable=AsyncMock, return_value=isolated_test_db), \
             patch("common.db_pool.get_pool", new_callable=AsyncMock, return_value=isolated_test_db):
            ctx = await ai_manager.build_cyberchad_context(
                "b",
                target_post_num=10,
                author_id=9001,
                limit_board=55,
                limit_author=3,
                limit_chad=4,
            )

        # Album media meta resolved even though post #10 is outside 55-row window
        assert "Рыжий кот спит на клавиатуре" in ctx
        assert "Железная кружка с крепким чаем" in ctx
        assert "[Медиа 1]" in ctx and "[Медиа 2]" in ctx
        # Block 5 strictly scoped to board_id='b'
        assert "Фраза строго с борды Бэ." in ctx
        assert "Секретная фраза с чужой борды ИНТ." not in ctx
        # Board Lore + recurring memes injected RIGHT BEFORE Block 1
        lore_idx = ctx.find("БЛОК ЛОРА ДОСКИ")
        block1_idx = ctx.find("=== [БЛОК 1:")
        assert lore_idx != -1 and block1_idx != -1 and lore_idx < block1_idx
        assert "слил десять тысяч в рулетке" in ctx
        assert "тягачи" in ctx


class TestFix6VoicePrechecksBurstCapAndMemory:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("flag", ["disable_ai_roasts", "hide_ai_slop", "is_isolated"])
    @patch("ai_manager.httpx.AsyncClient")
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    async def test_voice_roast_opt_out_stops_before_download_gemini_tts(self, mock_synth, mock_httpx, flag):
        uid = 7101
        shared_state.board_data["b"]["user_settings"][uid] = {flag: True}
        bot = AsyncMock()
        await ai_manager.transcribe_and_roast_voice_note(bot, _make_voice_msg(uid=uid), board_id="b", post_num=1)
        bot.get_file.assert_not_called()
        mock_httpx.assert_not_called()
        mock_synth.assert_not_called()

    @pytest.mark.asyncio
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=["fake-key"])
    @patch("ai_manager.httpx.AsyncClient")
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    async def test_voice_roast_cooldown_and_burst_cap_stop_before_gemini(self, mock_synth, mock_httpx, _mock_keys):
        bot = AsyncMock()
        bot.get_file.return_value = MagicMock(file_path="v.ogg", file_size=256)
        bot.download_file.return_value = io.BytesIO(b"MOCK_VOICE_" * 10)

        # User on 600s cooldown skipped before Gemini
        ai_manager.record_user_roast(7201)
        await ai_manager.transcribe_and_roast_voice_note(bot, _make_voice_msg(uid=7201, file_id="vf_cd"), board_id="b", post_num=2)
        mock_httpx.assert_not_called()
        mock_synth.assert_not_called()

        # Burst cap (3 per 10m) blocks 4th voice roast before Gemini
        for _ in range(3):
            record_voice_roast_fired("b")
        assert can_fire_voice_roast("b") is False
        await ai_manager.transcribe_and_roast_voice_note(bot, _make_voice_msg(uid=7202, file_id="vf_burst"), board_id="b", post_num=3)
        mock_httpx.assert_not_called()
        mock_synth.assert_not_called()

    @pytest.mark.asyncio
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=["fake-key"])
    @patch("ai_manager.httpx.AsyncClient")
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager._safe_send_roast", new_callable=AsyncMock)
    @patch("ai_manager._safe_send_voice_roast", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    async def test_voice_roast_records_burst_trims_tts_and_saves_only_user_transcript_to_memory(
        self, _mock_proc, mock_send_voice, _mock_send_txt, mock_synth, mock_httpx, _mock_keys, isolated_test_db
    ):
        long_verdict = (
            "Сорок секунд рассказывал про новый карбюратор, но так и не назвал причину поломки. "
            "Такое выступление больше похоже на репетицию перед зеркалом в гараже. "
            "И ещё три раза переспросил сам себя, будто в треде сидит экзаменационная комиссия. "
            "В следующий раз запиши короткий список симптомов вместо этого радиоспектакля."
        )
        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "candidates": [{
                    "content": {
                        "parts": [{"text": f"ТРАНСКРИПЦИЯ: Опять карбюратор на девятке заливает бензином.\nВЕРДИКТ: {long_verdict}"}]
                    }
                }]
            },
        )
        mock_httpx.return_value.__aenter__.return_value = mock_client
        mock_synth.return_value = (b"OGG_VOICE", CYBERCHAD_PRESETS["classic"])

        bot = AsyncMock()
        bot.get_file.return_value = MagicMock(file_path="v.ogg", file_size=256)
        bot.download_file.return_value = io.BytesIO(b"MOCK_VOICE_" * 10)

        with patch("common.database.get_pool", new_callable=AsyncMock, return_value=isolated_test_db), \
             patch("common.db_pool.get_pool", new_callable=AsyncMock, return_value=isolated_test_db):
            await ai_manager.transcribe_and_roast_voice_note(bot, _make_voice_msg(uid=7301, file_id="vf_mem"), board_id="b", post_num=50)

        mock_send_voice.assert_awaited_once()
        # TTS trimmed within dynamic 10-50s voice profile ceiling (up to 155w / 950c)
        tts_arg = mock_synth.call_args.args[0]
        assert len(tts_arg.split()) <= 155
        assert len(tts_arg) <= 950

        # Burst cap recorded
        for _ in range(2):
            record_voice_roast_fired("b")
        assert can_fire_voice_roast("b") is False

        # PersonaMemory stores ONLY user's real transcript snippet, NEVER AI verdict words
        clear_memory_cache()
        mem = await load_user_persona_memory("b", 7301, db=isolated_test_db)
        assert mem is not None
        assert any("карбюратор" in t for t in mem["topics"])
        assert all("радиоспектакл" not in q.lower() and "комиссия" not in q.lower() for q in mem["quotes"])

    @pytest.mark.asyncio
    @patch("ai_manager.MUSIC_ROASTS_ENABLED", True)
    @patch("common.token_pool.google_pool.get_all_active_tokens", return_value=[])
    @patch("common.token_pool.google_pool.tokens", [])
    @patch("summarize._load_google_keys", return_value=[])
    @patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
    @patch("ai_manager._safe_send_roast", new_callable=AsyncMock)
    @patch("ai_manager._safe_send_voice_roast", new_callable=AsyncMock)
    @patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
    @patch("common.database.add_music_roast", new_callable=AsyncMock)
    @patch("common.database.get_db", new_callable=AsyncMock)
    async def test_music_roast_trims_tts_and_saves_only_track_snippet_to_memory(
        self, _mock_db, _mock_add, _mock_proc, _mock_sv, _mock_sr, mock_synth, _mock_lk, _mock_keys, isolated_test_db
    ):
        long_music_verdict = (
            "Бас гудит как старый холодильник, а ударные сведены мимо ритма полностью. "
            "Вокал тонет в реверберации так глубоко, что слов не разобрать даже в наушниках. "
            "И вся эта конструкция тянется пять минут без единого запоминающегося перехода. "
            "Зато обложка нарисована с претензией на концептуальный альбом столетия."
        )
        mock_synth.return_value = (b"OGG_MUSIC", CYBERCHAD_PRESETS["classic"])
        bot = AsyncMock()
        bot.get_file.return_value = MagicMock(file_path="m.mp3", file_size=500)
        bot.download_file.return_value = io.BytesIO(b"MOCK_AUDIO_BYTES")

        msg = MagicMock()
        msg.from_user = MagicMock(id=7401, is_bot=False)
        msg.chat = MagicMock(id=7401)
        msg.is_system_message = False
        msg.caption = None
        msg.media_group_id = None
        msg.message_id = 77
        msg.audio = MagicMock(performer="KinoBand", title="SynthesizerNight", duration=120, file_size=500, file_id="af_mem", file_name="track.mp3")
        msg.document = None

        with patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock, return_value=f"ВЕРДИКТ: {long_music_verdict}\nОЦЕНКА: 8/10"), \
             patch("common.db_pool.get_pool", new_callable=AsyncMock, return_value=isolated_test_db):
            await ai_manager.handle_music_roast_batch(bot, [msg], board_id="b", stream="ru", post_num=77)

        tts_arg = mock_synth.call_args.args[0]
        assert len(tts_arg.split()) <= 155
        assert len(tts_arg) <= 950

        clear_memory_cache()
        mem = await load_user_persona_memory("b", 7401, db=isolated_test_db)
        assert mem is not None
        assert any("kinoband" in q.lower() or "synthesizernight" in q.lower() for q in mem["quotes"])
        assert all("холодильник" not in q.lower() and "ревербераци" not in q.lower() for q in mem["quotes"])


class TestOwnerFeedbackPromptsAndMoods:
    def test_mood_flavors_purged_bleed_and_added_fresh_b_registers(self):
        moods = set(ai_manager.CHAD_MOOD_FLAVORS.keys())
        for banned in ("condescending_patron", "schizo_paranoid", "manic_rage"):
            assert banned not in moods
        for fresh in (
            "cold_scalpel", "dark_ironist", "street_brawler",
            "fed_up_bouncer", "sarcastic_snob", "hell_fact_checker",
        ):
            assert fresh in moods
        joined = " ".join(m["prompt_instruction"].lower() for m in ai_manager.CHAD_MOOD_FLAVORS.values())
        for bleed in ("кубики", "5g", "биореактор", "санитаров", "детдомовцем"):
            assert bleed not in joined

    def test_system_prompt_has_grounding_lock_and_bans_poka_template_and_schizo_bleed(self):
        prompt = ai_manager.CYBERCHAD_SYSTEM_JSON_PROMPT
        assert len(prompt) < 10000
        low = prompt.lower()
        assert "grounding lock" in low
        assert "пока" in low and "окончательно" in low
        for schizo_word in ("галоперидол", "5g", "санитары", "биореактор", "пнд"):
            assert schizo_word in low
        for banned_example in ("в синюю тетрадку", "поднимаешь ты пока"):
            assert banned_example not in low


class TestCyberchadVoiceCaptionRepairs:
    @pytest.mark.asyncio
    async def test_broadcaster_voice_caption_deduplicates_reply_preserves_thread_and_strips_spoiler(self):
        from broadcaster import MessageBroadcaster, _format_main_text, _format_message_body

        # 1. Strips <tg-spoiler> and theatrical persona title cleanly (no persona theater in captions)
        spoiled = {
            "type": "voice",
            "persona_id": "bunker_schizo",
            "is_cyberchad": True,
            "caption": "📻 Сводка Дежурного по 5G\n\n<tg-spoiler>📝 <i>Очень длинный текст транскрипции голосового ответа, который точно длиннее восьмидесяти символов</i></tg-spoiler>",
        }
        assert _format_main_text(spoiled) is None

        # 2. Preserves thread link suffix while stripping theatrical title and duplicate (>>N)
        threaded = {
            "type": "voice",
            "persona_id": "interrogator",
            "is_cyberchad": True,
            "reply_to_post": 632807,
            "caption": "🪖 Допрос Бати-дознавателя (>>632807)\n\n🧵 <a href=\"https://tgach.top/b/res/100.html#632825\">[Тред: Разбор треда]</a>",
        }
        fmt_threaded = _format_main_text(threaded)
        assert fmt_threaded == "🧵 <a href=\"https://tgach.top/b/res/100.html#632825\">[Тред: Разбор треда]</a>"

        # 3. Full transcript stuffed into legacy caption is dropped cleanly
        legacy_dump = (
            "Гражданин анон, ваши показания расходятся уже во втором предложении подряд, "
            "так что отправляем дело на доследование немедленно."
        )
        assert _format_main_text({
            "type": "voice",
            "persona_id": "night_doomer",
            "is_cyberchad": True,
            "caption": legacy_dump,
            "roast_text": legacy_dump,
        }) is None

        # 4. When reply_to_post is absent, (>>777) ref is preserved as minimal <code>&gt;&gt;777</code>
        assert _format_main_text({
            "type": "voice",
            "is_cyberchad": True,
            "caption": "🔥 Разъёб от Киберчеда (>>777)",
        }) == "<code>&gt;&gt;777</code>"

        # 5. End-to-end MessageBroadcaster: normalizes persona header & prevents (>>632966 (You)) double-wrap
        shared_state.messages_storage[632807] = {
            "post_num": 632807,
            "board_id": "b",
            "author_id": 55501,
            "content": {"type": "text", "text": "Исходный пост"},
        }
        shared_state.board_data.setdefault("b", {
            "users": {"active": {55501}, "banned": set()},
            "user_settings": {},
        })
        shared_state.board_data["b"]["users"]["active"].add(55501)
        mock_bot = AsyncMock()
        mock_bot.send_voice = AsyncMock(return_value=MagicMock(message_id=999, voice=MagicMock(file_id="v_ok")))

        cfg = shared_state.BroadcastConfig(
            bot_instance=mock_bot,
            board_id="b",
            recipients={55501},
            content={
                "type": "voice",
                "voice_bytes": b"OggS" + b"\x00" * 100,
                "caption": "🪖 Допрос Бати-дознавателя (>>632807)",
                "roast_text": "Дело ясное, показания путаются.",
                "persona_id": "interrogator",
                "is_cyberchad": True,
                "is_ai_roast": True,
                "reply_to_post": 632807,
                "post_num": 632825,
                "header": "🔥 КИБЕРЧЕД 🔥\nПост №632825",
            },
        )
        bc = MessageBroadcaster(cfg)
        with patch("broadcaster.get_post_copies", new_callable=AsyncMock, return_value=[]), \
             patch("broadcaster.add_post_copies", new_callable=AsyncMock), \
             patch("broadcaster.register_file_owner", new_callable=AsyncMock):
            await bc.broadcast()

        mock_bot.send_voice.assert_awaited_once()
        sent_caption = mock_bot.send_voice.call_args.kwargs["caption"]
        assert "Пост №632825" in sent_caption
        assert "БАТЯ-ДОЗНАВАТЕЛЬ" not in sent_caption
        assert "КИБЕРЧЕД" not in sent_caption
        assert "<code>&gt;&gt;632807 (You)</code>" in sent_caption
        assert "(>>632807" not in sent_caption

        body_other = await _format_message_body(
            content={
                "type": "voice",
                "caption": "🔥 Разъёб от Киберчеда (>>632966)",
                "is_cyberchad": True,
                "reply_to_post": 632966,
            },
            user_id_for_context=123,
            post_data={},
            reply_to_post_author_id=456,
        )
        assert "<code>&gt;&gt;632966</code>" in body_other
        assert "(>>632966)" not in body_other

    def test_apply_shadow_autoreplace_skips_ai_and_system_posts(self):
        import post_helpers

        ai_content = {
            "type": "voice",
            "caption": "🔥 Разъёб от Киберчеда про пыню",
            "is_cyberchad": True,
            "is_ai_roast": True,
        }
        res = post_helpers.apply_shadow_autoreplace(ai_content)
        assert res["caption"] == "🔥 Разъёб от Киберчеда про пыню"

    @pytest.mark.asyncio
    async def test_execute_auto_roast_uses_varied_caption_and_persona_metadata(self):
        import post_helpers

        shared_state.board_data["b"] = {
            "users": {"active": {10}, "banned": set()},
            "user_settings": {},
            "last_auto_roast_time": 0.0,
        }
        mock_enq = AsyncMock()
        with patch("ai_manager.build_cyberchad_context", new=AsyncMock(return_value="ctx")), \
             patch("post_helpers.summarize_text_with_hf", new=AsyncMock(return_value=json.dumps({"reply": True, "text": "В тред ворвались по фактам без воды."}))), \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new=AsyncMock(return_value=(b"OGG_OK", None))), \
             patch("post_helpers.create_post", new=AsyncMock(return_value=4243)), \
             patch("post_helpers.format_header", new=AsyncMock(return_value="Пост №4243")), \
             patch("post_helpers.update_post_content", new=AsyncMock()), \
             patch("post_helpers.enqueue_board_message", mock_enq), \
             patch("time.time", return_value=1_700_000_000.0):
            await post_helpers.execute_auto_roast("b", stream="ru")

        mock_enq.assert_awaited_once()
        published_content = mock_enq.call_args.args[1]["content"]
        assert published_content["caption"] in post_helpers._AUTO_ROAST_CAPTIONS_RU
        assert published_content["persona_id"] == "cyberchad"
        assert published_content["persona_title"] == "Киберчед"
        assert len(published_content["caption"]) < 80
        assert "<tg-spoiler>" not in published_content["caption"]
