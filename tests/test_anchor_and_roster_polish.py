# -*- coding: utf-8 -*-
"""Unit tests for Anchor cooldown pre-filtering, length profile trimming, logs, roster rebalance, and witching_hour."""
from __future__ import annotations

import asyncio
import json
import random
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import anchor_bot
import common.cyberchad_coordinator as coordinator
import common.persona_memory as persona_memory
import common.persona_roster as persona_roster
import common.tts_engine as tts_engine
import shared_state
import witching_hour

MSK = timezone(timedelta(hours=3))

SAMPLE_CONTEXT = (
    "=== [БЛОК 3: ИСТОРИЯ ЧАТА] ===\n"
    "• >>1004 Анон [a1b2]: Купил старый генератор на дачу и теперь ищу карбюратор в гаражах.\n"
    "• >>1005 Анон [c3d4]: Заказал зимнюю резину на жигуль и жду доставку с прошлой недели.\n"
)


@pytest.fixture(autouse=True)
def _reset_state():
    anchor_bot._msg_counter.clear()
    anchor_bot._last_anchor_ts.clear()
    anchor_bot._last_silence_backoff_ts.clear()
    anchor_bot._hourly_count.clear()
    anchor_bot._in_flight_ts.clear()
    anchor_bot._SEEDED_BOARDS.clear()
    coordinator.clear_coordinator_state()
    persona_memory.clear_memory_cache()
    persona_roster._RECENT_ANCHOR_PERSONAS.clear()
    persona_roster._RECENT_NON_CHAD_PERSONAS.clear()
    shared_state.messages_storage.clear()
    witching_hour._last_ghost_post_ts.clear()
    witching_hour._last_any_ghost_ts = 0.0
    yield
    anchor_bot._msg_counter.clear()
    anchor_bot._last_anchor_ts.clear()
    anchor_bot._last_silence_backoff_ts.clear()
    anchor_bot._hourly_count.clear()
    anchor_bot._in_flight_ts.clear()
    anchor_bot._SEEDED_BOARDS.clear()
    coordinator.clear_coordinator_state()
    persona_memory.clear_memory_cache()
    persona_roster._RECENT_ANCHOR_PERSONAS.clear()
    persona_roster._RECENT_NON_CHAD_PERSONAS.clear()
    shared_state.messages_storage.clear()
    witching_hour._last_ghost_post_ts.clear()
    witching_hour._last_any_ghost_ts = 0.0


class TestAnchorPreFilterAndCooldown:
    @pytest.mark.asyncio
    async def test_same_anon_cooldown_filters_before_sleep_and_llm(self):
        now = 1_700_000_000.0
        shared_state.messages_storage[1004] = {
            "board_id": "b",
            "author_id": 555001,
            "content": {"type": "text", "text": "Купил старый генератор на дачу."},
        }
        shared_state.messages_storage[1005] = {
            "board_id": "b",
            "author_id": 555001,
            "content": {"type": "text", "text": "Заказал зимнюю резину на жигуль."},
        }
        # Put author 555001 on same_anon_cooldown while keeping board cooldown clear
        coordinator._BOARD_ANON_LAST_TS[("b", 555001)] = now - 60.0

        with patch("anchor_bot.time.time", return_value=now), \
             patch("anchor_bot.asyncio.sleep", new_callable=AsyncMock) as mock_sleep, \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock) as mock_llm, \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_post:
            ok = await anchor_bot.fire_anchor_post(
                AsyncMock(), "b", "ru", SAMPLE_CONTEXT, persona=persona_roster.PERSONA_ROSTER["cyberchad"]
            )

        assert ok is False
        mock_sleep.assert_not_awaited()
        mock_llm.assert_not_awaited()
        mock_post.assert_not_awaited()
        assert anchor_bot._last_silence_backoff_ts.get("b") == now

    @pytest.mark.asyncio
    async def test_generate_anchor_decision_excludes_cooldown_author_from_prompt(self):
        now = 1_700_000_000.0
        shared_state.messages_storage[1004] = {
            "board_id": "b",
            "author_id": 555002,
            "content": {"type": "text", "text": "Купил старый генератор на дачу."},
        }
        shared_state.messages_storage[1005] = {
            "board_id": "b",
            "author_id": 555003,
            "content": {"type": "text", "text": "Заказал зимнюю резину на жигуль."},
        }
        coordinator._BOARD_ANON_LAST_TS[("b", 555002)] = now - 120.0
        captured_prompts: list[str] = []

        async def fake_llm(prompt, text_dump, **kwargs):
            captured_prompts.append(text_dump)
            return json.dumps(
                {
                    "reply": True,
                    "target_post_num": 1005,
                    "text": "Зимнюю резину на жигуль быстрее самому связать из валенка.",
                },
                ensure_ascii=False,
            )

        with patch("anchor_bot.time.time", return_value=now), \
             patch("summarize.summarize_text_with_hf", side_effect=fake_llm):
            decision = await anchor_bot.generate_anchor_decision(
                SAMPLE_CONTEXT,
                board_id="b",
                persona=persona_roster.PERSONA_ROSTER["cyberchad"],
                recent_outputs=[],
            )

        assert decision["reply"] is True
        assert decision["target_post_num"] == 1005
        assert len(captured_prompts) == 1
        assert "Допустимые target_post_num: [1005]" in captured_prompts[0]


class TestAnchorLengthProfileAndLogs:
    def test_resolve_anchor_trim_limits_honors_profile_and_fallback(self):
        assert anchor_bot._resolve_anchor_trim_limits(None) == (
            anchor_bot.ANCHOR_MAX_WORDS,
            anchor_bot.ANCHOR_MAX_CHARS,
        )
        assert anchor_bot._resolve_anchor_trim_limits({}) == (
            anchor_bot.ANCHOR_MAX_WORDS,
            anchor_bot.ANCHOR_MAX_CHARS,
        )
        assert anchor_bot._resolve_anchor_trim_limits({"max_words": 40, "max_chars": 260}) == (40, 260)
        # Upper-bound safety cap (e.g., epic_50s 155/950 bounded by 150/920)
        assert anchor_bot._resolve_anchor_trim_limits({"max_words": 155, "max_chars": 950}) == (
            anchor_bot.ANCHOR_MAX_WORDS,
            anchor_bot.ANCHOR_MAX_CHARS,
        )

    @pytest.mark.asyncio
    async def test_generate_anchor_decision_and_reply_honor_short_profile(self):
        short_profile = dict(coordinator.VOICE_LENGTH_PROFILES["short_10s"])
        sent = "Старый карбюратор на дачном генераторе гремит громче твоих отмазок в гараже."
        long_output = " ".join([sent] * 8)
        llm_json = json.dumps(
            {"reply": True, "target_post_num": 1004, "text": long_output},
            ensure_ascii=False,
        )
        with patch("anchor_bot.pick_voice_length_profile", return_value=short_profile), \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value=llm_json):
            decision = await anchor_bot.generate_anchor_decision(
                SAMPLE_CONTEXT,
                board_id="b",
                persona=persona_roster.PERSONA_ROSTER["cyberchad"],
                recent_outputs=[],
            )
        assert decision["reply"] is True
        assert len(decision["text"].split()) <= short_profile["max_words"]
        assert len(decision["text"]) <= short_profile["max_chars"]
        assert decision["length_profile"]["tier"] == "short_10s"

        with patch("anchor_bot.pick_voice_length_profile", return_value=short_profile), \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value=long_output):
            reply = await anchor_bot.generate_anchor_reply(
                ["Пост про генератор и карбюратор"],
                board_id="b",
                persona=persona_roster.PERSONA_ROSTER["cyberchad"],
                recent_outputs=[],
            )
        assert reply is not None
        assert len(reply.split()) <= short_profile["max_words"]
        assert len(reply) <= short_profile["max_chars"]

    @pytest.mark.asyncio
    async def test_fire_anchor_post_logs_gemini_voice_and_3tuple_meta(self, capsys):
        spec = persona_roster.PERSONA_ROSTER["oldfag_2007"]
        short_profile = dict(coordinator.VOICE_LENGTH_PROFILES["short_10s"])
        llm_json = json.dumps(
            {
                "reply": True,
                "target_post_num": 1004,
                "text": "Искать карбюратор на генератор по гаражам — отличное занятие до весны.",
            },
            ensure_ascii=False,
        )

        async def fake_synth(*args, **kwargs):
            return (
                b"OggS" + b"\x00" * 120,
                tts_engine.CYBERCHAD_PRESETS["studio_radio"],
                "gemini:gemini-3.8-flash-tts:Algenib",
            )

        with patch("anchor_bot.pick_voice_length_profile", return_value=short_profile), \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value=llm_json), \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", side_effect=fake_synth), \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock):
            ok = await anchor_bot.fire_anchor_post(
                AsyncMock(), "b", "ru", SAMPLE_CONTEXT, persona=spec
            )

        assert ok is True
        out = capsys.readouterr().out
        assert "gemini_voice=Algenib" in out
        assert "model=ru_RU-ruslan-medium.onnx" not in out
        assert "tts=gemini:gemini-3.8-flash-tts:Algenib" in out


class TestPersonaRosterRebalanceAndAntiTics:
    def test_weights_sum_to_100_and_waifu_stays_excluded(self):
        roster = persona_roster.PERSONA_ROSTER
        assert roster["cyberchad"].weight == 56
        for pid in ("bunker_schizo", "oldfag_2007", "interrogator", "night_doomer"):
            assert roster[pid].weight == 11
        assert sum(p.weight for p in roster.values()) == 100
        assert "waifu" not in roster
        assert persona_roster.WAIFU_PERSONA_SPEC.weight == 0

    def test_distribution_reduces_cyberchad_dominance_to_around_60_percent(self):
        rng_state = random.getstate()
        random.seed(42)
        try:
            counts = Counter(
                persona_roster.pick_anchor_persona("b_dist", hour_msk=15).persona_id
                for _ in range(5000)
            )
        finally:
            random.setstate(rng_state)

        chad_share = counts["cyberchad"] / 5000.0
        assert 0.55 <= chad_share <= 0.67, f"Unexpected cyberchad share: {chad_share:.3f} ({counts})"
        for pid in ("bunker_schizo", "oldfag_2007", "interrogator", "night_doomer"):
            share = counts[pid] / 5000.0
            assert share >= 0.06, f"Secondary persona {pid} starved: {share:.3f}"

    def test_anti_tic_and_anon_tag_rules_present_and_example_cleaned(self):
        for pid, spec in persona_roster.PERSONA_ROSTER.items():
            prompt = spec.system_prompt
            assert "первые 5 слов" in prompt, f"Missing first-5-words rule in {pid}"
            assert "АНОНИМНЫЙ тег/ID" in prompt, f"Missing anon-tag rule in {pid}"
            assert "в телеграме твой ник" in prompt.lower(), f"Missing TG-nick ban in {pid}"
        examples_part = persona_roster.PERSONA_ROSTER["cyberchad"].system_prompt.split(
            "ОБЩИЕ ПРАВИЛА ПОДАЧИ:", 1
        )[0]
        assert "— это, блядь," not in examples_part
        assert "— это, блядь," not in persona_roster.PERSONA_ROSTER["cyberchad"].system_prompt.split(
            "ЗАПРЕЩЁН заученный зачин", 1
        )[0]


class TestWitchingHourPolishAndSafety:
    @pytest.mark.asyncio
    async def test_ghost_tick_uses_is_system_header_and_is_shadow_zero(self, monkeypatch):
        nye_ts = datetime(2026, 12, 31, 2, 30, 0, tzinfo=MSK).timestamp()
        monkeypatch.setenv("NY_EVENT_ENABLED", "1")
        monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
        monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
        header_mock = AsyncMock(return_value="HDR")
        send_mock = AsyncMock()
        fake_main = SimpleNamespace(
            board_data={"b": {"recipients": {101, 202}}},
            state={"post_counter": 500},
            format_header=header_mock,
            send_message_to_users=send_mock,
            BroadcastConfig=shared_state.BroadcastConfig,
            get_board_chunk=AsyncMock(return_value="контекст"),
        )
        with patch("witching_hour.time.time", return_value=nye_ts), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.01), \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, side_effect=RuntimeError("llm down")):
            posted = await witching_hour._run_ghost_tick(AsyncMock(), _main=fake_main)

        assert posted is True
        header_mock.assert_awaited_once()
        assert header_mock.call_args.kwargs["is_system"] is True
        cfg = send_mock.call_args.args[0]
        assert cfg.content["is_shadow"] == 0
        assert cfg.content["is_system_message"] is True
        assert "ПЬЯНЫЙ ДЕД МОРОЗ" in cfg.content["text"]

        # Immediate second tick blocked by cooldown
        with patch("witching_hour.time.time", return_value=nye_ts + 60.0), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.01):
            assert await witching_hour._run_ghost_tick(AsyncMock(), _main=fake_main) is False

    @pytest.mark.asyncio
    async def test_ghost_tick_blocks_outside_window_and_empty_recipients(self):
        day_ts = datetime(2026, 12, 31, 15, 0, 0, tzinfo=MSK).timestamp()
        night_ts = datetime(2026, 12, 31, 3, 15, 0, tzinfo=MSK).timestamp()
        send_mock = AsyncMock()
        fake_empty = SimpleNamespace(
            board_data={"b": {"recipients": set()}},
            state={"post_counter": 10},
            format_header=AsyncMock(return_value="HDR"),
            send_message_to_users=send_mock,
            BroadcastConfig=shared_state.BroadcastConfig,
        )
        with patch("witching_hour.time.time", return_value=day_ts), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.01):
            assert await witching_hour._run_ghost_tick(AsyncMock(), _main=fake_empty) is False

        with patch("witching_hour.time.time", return_value=night_ts), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.01):
            assert await witching_hour._run_ghost_tick(AsyncMock(), _main=fake_empty) is False
        send_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_scheduler_and_ghost_worker_exit_cleanly_on_cancel(self):
        with patch("witching_hour.asyncio.sleep", side_effect=asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await witching_hour.witching_hour_scheduler()
            with pytest.raises(asyncio.CancelledError):
                await witching_hour.witching_hour_ghost_worker(AsyncMock())
