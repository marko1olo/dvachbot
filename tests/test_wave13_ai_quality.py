# -*- coding: utf-8 -*-
"""Wave 13 regression tests: AI quality, 4th-wall guard, immunity skip, NY hangover, bunker_schizo, Catbox log, digest thresholds/audit/buttons, and DM UX hooks."""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import ai_manager
import daily_digest
import shared_state
from common import persona_roster, persona_sanitizer, season_config
from site_tgach import catbox

MSK = timezone(timedelta(hours=3))


def _msk_ts(y: int, mo: int, d: int, h: int, mi: int = 0) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=MSK).timestamp()


class TestSeasonHangoverWindowAndPrompts:
    def test_hangover_strictly_jan1_morning_6_to_15_msk(self, monkeypatch):
        monkeypatch.setenv("NY_EVENT_ENABLED", "1")
        monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
        monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")

        assert season_config.get_ny_event_phase(_msk_ts(2027, 1, 1, 5, 59)) == "nye"
        assert season_config.get_ny_event_phase(_msk_ts(2027, 1, 1, 6, 0)) == "hangover"
        assert season_config.get_ny_event_phase(_msk_ts(2027, 1, 1, 14, 59)) == "hangover"
        assert season_config.get_ny_event_phase(_msk_ts(2027, 1, 1, 15, 0)) == "holidays"
        assert season_config.get_ny_event_phase(_msk_ts(2027, 1, 1, 22, 0)) == "holidays"
        assert season_config.get_ny_event_phase(_msk_ts(2027, 1, 2, 0, 13)) == "holidays"
        assert season_config.get_ny_event_phase(_msk_ts(2027, 1, 2, 11, 59)) == "holidays"

    def test_waifu_jan1_evening_has_no_hangover_and_morning_is_optional_warm(self, monkeypatch):
        monkeypatch.setenv("NY_EVENT_ENABLED", "1")
        monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
        monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")

        with patch("time.time", return_value=_msk_ts(2027, 1, 1, 22, 0)):
            evening_prompt = ai_manager._build_cast_system_prompt("waifu", is_direct=True)
        assert "оливье" not in evening_prompt.lower()
        assert "СЕЗОННЫЙ ШТРИХ" not in evening_prompt

        with patch("time.time", return_value=_msk_ts(2027, 1, 1, 10, 0)):
            morning_prompt = ai_manager._build_cast_system_prompt("waifu", is_direct=True)
        assert "ОПЦИОНАЛЬНО" in morning_prompt
        assert "тёплой, игривой" in morning_prompt.lower()


class TestFourthWallGuardAndSanitizer:
    @pytest.mark.parametrize(
        "leak_line",
        [
            "Мой агрессивный код не даёт мне ответить мягко.",
            "Тут сработал блокирующий механизм фильтрации.",
            "Из-за ограничений модели я не могу раскрыть детали.",
            "Приходится балансировать между агрессивностью и правилами.",
            "Мой системный промпт требует грубости.",
        ],
    )
    def test_meta_leak_re_catches_642613_patterns(self, leak_line):
        cleaned, status = persona_sanitizer.sanitize_persona_output(
            leak_line,
            fallback_pool=("Запасная строка.",),
        )
        assert status == "meta_replaced"
        assert cleaned == "Запасная строка."

    def test_meta_leak_does_not_block_regular_slang(self):
        normal = "Понтов на три тома, а по факту код у тебя дырявый и руки кривые."
        cleaned, status = persona_sanitizer.sanitize_persona_output(
            normal,
            fallback_pool=("Запасная строка.",),
        )
        assert status == "ok"
        assert cleaned == normal

    def test_parse_cyberchad_response_and_waifu_fallback_on_4th_wall(self):
        raw = json.dumps({
            "reply": True,
            "text": "Сработал блокирующий механизм, так что не отвечу как раньше.",
        })
        parsed_w = ai_manager.parse_cyberchad_response(raw, persona_id="waifu", board_id="b")
        assert parsed_w["reply"] is True
        assert parsed_w["text"] in persona_roster.PERSONA_ROSTER["waifu"].fallback_lines


class TestImmunityBannerSkipAndPrompts:
    @pytest.mark.asyncio
    async def test_schedule_persona_reply_skips_immunity_banner_and_system_message(self):
        shared_state.messages_storage.clear()
        ai_manager._persona_processed_posts.clear()
        banner = "🛡 Автор поста #642763 имеет временный иммунитет от травли и вотемута!"
        with patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock) as mock_llm:
            await ai_manager.schedule_persona_reply(
                AsyncMock(),
                "b",
                642763,
                banner,
                "ru",
                is_admin_trigger=True,
                is_dialogue=True,
            )
            mock_llm.assert_not_awaited()

        shared_state.messages_storage[642764] = {
            "post_num": 642764,
            "author_id": 12345,
            "content": {"type": "text", "text": "Обычный текст", "is_system_message": True},
        }
        try:
            with patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock) as mock_llm2:
                await ai_manager.schedule_persona_reply(
                    AsyncMock(),
                    "b",
                    642764,
                    "Обычный текст",
                    "ru",
                    is_admin_trigger=True,
                    is_dialogue=True,
                )
                mock_llm2.assert_not_awaited()
        finally:
            shared_state.messages_storage.clear()

    @pytest.mark.asyncio
    async def test_intervention_skips_immunity_banner_642763(self):
        banner = "🛡 Автор поста #642763 имеет временный иммунитет от травли и вотемута!"
        with patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock) as mock_llm:
            res = await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
                AsyncMock(), "b", 555111, banner, post_num=642763, is_rate_checked=True
            )
        assert res is False
        mock_llm.assert_not_awaited()

    def test_amulet_prompts_ban_burning_cliches_and_clinical_jargon(self):
        for p in (
            ai_manager.CYBERCHAD_AMULET_ADORATION_PROMPT,
            ai_manager.CYBERCHAD_AMULET_DEFENSE_PROMPT,
        ):
            assert "клиническ" in p.lower()
            assert "деградаци" in p.lower()
            assert "жжётся/впивается" in p.lower() or "жжёт пальцы/впивается" in p.lower()

        for pool_line in (
            ai_manager._AMULET_ADORATION_FALLBACK_BY_GROUP["grudge"]
            + ai_manager._AMULET_DEFENSE_FALLBACK_BY_GROUP["grudge"]
        ):
            assert "жжётся" not in pool_line.lower()
            assert "жгучий талисман" not in pool_line.lower()
            assert "как трансформатор" not in pool_line.lower()

        assert "жжётся" not in ai_manager.AMULET_MODE_DESCRIPTIONS["grudge"].lower()
        assert "жжётся" not in ai_manager.CHAD_AMULET_ADORATION_MOODS["burning_talisman"]["prompt_instruction"].lower()
        assert "оберег опять заставил" not in ai_manager.CHAD_AMULET_DEFENSE_MOODS["reluctant_bouncer"]["prompt_instruction"].lower()

    def test_music_roast_prompts_forbid_pod_etot_cliches_and_olivier_and_keep_scale(self):
        tone = ai_manager.MUSIC_ROAST_TONES["aggressive_assault"]
        single_p = ai_manager.build_single_music_roast_prompt("Artist", "Song", "2:30", "song.mp3", tone)
        batch_p = ai_manager.build_batch_music_roast_prompt(
            [{"artist": "A", "title": "S", "dur_str": "2:00"}],
            tone,
        )
        for p in (ai_manager.MUSIC_ROAST_SYSTEM_PROMPT, single_p, batch_p):
            assert "Под этот унылый" in p
            assert "Под этот мерзкий" in p
            assert "прокисший оливье" in p.lower()
        assert "ШКАЛА ГОВНОЕДСТВА" in ai_manager.MUSIC_ROAST_SYSTEM_PROMPT


class TestPersonaRosterAndCatbox:
    def test_secondary_persona_titles_are_distinct(self):
        roster = persona_roster.PERSONA_ROSTER
        assert roster["bunker_schizo"].title == "Дежурный по 5G"
        assert roster["oldfag_2007"].title == "Олдфаг-2007"
        assert roster["interrogator"].title == "Батя-дознаватель"
        assert roster["night_doomer"].title == "Ночной думер"
        assert roster["waifu"].title == "Кибервайфу"
        assert roster["cyberchad"].title == "Киберчед"

    def test_bunker_schizo_diversified_without_cliche_regurgitation(self):
        spec = persona_roster.PERSONA_ROSTER["bunker_schizo"]
        joined_fb = " ".join(spec.fallback_lines).lower()
        for banned_cliche in ("вышка 5g", "5g-излучен", "обэп", "пнд", "галоперидол", "масонские тягачи"):
            assert banned_cliche not in joined_fb, f"Cliché '{banned_cliche}' still in bunker_schizo fallbacks"
        sp_low = spec.system_prompt.lower()
        for fresh_motif in ("кв-частот", "электросчётчик", "курьер", "кассов", "архивн", "dns", "магнитн"):
            assert fresh_motif in sp_low, f"Missing fresh motif '{fresh_motif}' in bunker_schizo prompt"
        assert "категорически запрещено тащить в каждый ответ" in sp_low

    def test_catbox_disable_logs_real_env_var_name(self, caplog, monkeypatch):
        monkeypatch.setattr(catbox, "CATBOX_HASH", "fake_hash_123")
        monkeypatch.setattr(catbox, "_CATBOX_HASH_DISABLED", False)
        monkeypatch.setattr(catbox, "_CATBOX_HASH_DISABLED_UNTIL", 0.0)
        with caplog.at_level(logging.WARNING, logger="catbox"):
            catbox._disable_bad_catbox_hash()
        assert any("CATBOX_USER_HASH" in rec.message for rec in caplog.records)
        assert not any(
            "CATBOX_HASH" in rec.message and "CATBOX_USER_HASH" not in rec.message
            for rec in caplog.records
        )


class TestDailyDigestWave13:
    @pytest.mark.asyncio
    async def test_sacred_pasta_threshold_blocks_single_reaction_and_allows_two(self, isolated_test_db):
        db = isolated_test_db
        start_ts = 1767225600.0  # 2026-12-31/2027-01-01 window
        end_ts = start_ts + 86400

        await db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, content, text_content, timestamp) "
            "VALUES (9001, 'b', 41001, ?, 'Одинокая слеза', ?)",
            (json.dumps({"text": "Одинокая слеза", "reactions": {"users": {"42001": ["😢"]}}}), start_ts + 10),
        )
        stats_one = await daily_digest.collect_daily_reaction_stats(db, start_ts, end_ts, "2027-01-01")
        assert stats_one.sacred_pasta_post_num is None
        assert stats_one.sacred_pasta_reactions == 0

        # Also guard award_daily_digest_winners even if called manually with 1 reaction
        manual_one = daily_digest.DailyReactionStats(
            digest_date="2027-01-01",
            start_ts=start_ts,
            end_ts=end_ts,
            total_posts=1,
            total_reactions=1,
            sacred_pasta_post_num=9001,
            sacred_pasta_author_id=41001,
            sacred_pasta_reactions=1,
            sacred_pasta_snippet="Одинокая слеза",
        )
        award_one = await daily_digest.award_daily_digest_winners(db, manual_one, is_published=True)
        assert award_one["sacred_pasta"] is None
        async with db.execute(
            "SELECT sacred_pasta_reward, payload_json FROM DailyDigestHistory WHERE digest_date = '2027-01-01'"
        ) as cur:
            row = await cur.fetchone()
        assert row is not None
        assert row[0] == 0.0
        payload = json.loads(row[1])
        assert "digest_voice_script" in payload and payload["digest_voice_script"]

        # 2 distinct reactors qualify for sacred_pasta
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, content, text_content, timestamp) "
            "VALUES (9002, 'b', 41002, ?, 'Две реакции мысли', ?)",
            (
                json.dumps({
                    "text": "Две реакции мысли",
                    "reactions": {"users": {"42001": ["🤔"], "42002": ["🤯"]}},
                }),
                start_ts + 20,
            ),
        )
        stats_two = await daily_digest.collect_daily_reaction_stats(db, start_ts, end_ts, "2027-01-02")
        assert stats_two.sacred_pasta_post_num == 9002
        assert stats_two.sacred_pasta_reactions == 2

    @pytest.mark.asyncio
    async def test_publish_digest_voice_recap_attaches_compact_inline_buttons(self, monkeypatch):
        monkeypatch.setenv("DAILY_DIGEST_VOICE_ENABLED", "1")
        stats = daily_digest.DailyReactionStats(
            digest_date="2027-01-01",
            start_ts=1767225600.0,
            end_ts=1767312000.0,
            total_posts=12,
            total_reactions=30,
        )
        bot = AsyncMock()
        bot.get_me = AsyncMock(return_value=MagicMock(username="dvach_chatbot"))
        with patch(
            "common.tts_engine.synthesize_cyberchad_voice_with_meta",
            new_callable=AsyncMock,
            return_value=(b"OggS" + b"\x00" * 64, None),
        ):
            ok = await daily_digest.publish_digest_voice_recap(bot, -1002827087363, stats)
        assert ok is True
        kb = bot.send_voice.call_args.kwargs["reply_markup"]
        # Channels MUST use DM deep-link URLs (never callback_data posting hubs into the news channel!)
        assert all(btn.callback_data is None for row in kb.inline_keyboard for btn in row)
        urls = [btn.url for row in kb.inline_keyboard for btn in row]
        assert urls == [
            "https://t.me/dvach_chatbot?start=bet",
            "https://t.me/dvach_chatbot?start=court",
            "https://t.me/dvach_chatbot?start=stats_hub",
        ]
        # Private DM chats still get instant callback_data buttons
        dm_kb = daily_digest._build_digest_voice_keyboard(is_channel=False)
        dm_cbs = [btn.callback_data for row in dm_kb.inline_keyboard for btn in row]
        assert dm_cbs == ["bet:hub", "court:info", "shub:menu"]

    @pytest.mark.asyncio
    async def test_publish_daily_digest_blocks_dead_channel_even_if_explicit(self):
        stats = daily_digest.DailyReactionStats(
            digest_date="2027-01-01",
            start_ts=1767225600.0,
            end_ts=1767312000.0,
        )
        bot = AsyncMock()
        ok = await daily_digest.publish_daily_digest(bot, stats, target_chat_id=-1002940230858)
        assert ok is False
        bot.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_publish_daily_digest_masks_isolated_and_keeps_public_tag(self, isolated_test_db):
        db = isolated_test_db
        iso_uid = 810001
        pub_uid = 810002
        await db.execute(
            "INSERT INTO Users (user_id, board_id, status, is_isolated) VALUES (?, 'b', 'active', 1)",
            (iso_uid,),
        )
        await db.execute(
            "INSERT INTO Users (user_id, board_id, status, is_isolated) VALUES (?, 'b', 'active', 0)",
            (pub_uid,),
        )
        await db.commit()

        from common.anon_identity import get_anon_id
        stats = daily_digest.DailyReactionStats(
            digest_date="2027-01-03",
            start_ts=1767398400.0,
            end_ts=1767484800.0,
            total_posts=10,
            total_reactions=20,
            based_op_id=iso_uid,
            based_op_reactions=5,
            clown_id=pub_uid,
            clown_reactions=4,
        )
        bot = AsyncMock()
        bot.send_message.return_value = MagicMock(message_id=123)
        with patch.object(daily_digest, "publish_digest_voice_recap", new_callable=AsyncMock, return_value=True):
            ok = await daily_digest.publish_daily_digest(bot, stats, target_chat_id=-1002827087363, db=db)
        assert ok is True
        text = bot.send_message.call_args.kwargs["text"]
        assert get_anon_id(iso_uid, stream="ru") not in text
        assert get_anon_id(pub_uid, stream="ru") in text


class TestContextualDmUxHooks:
    @pytest.mark.asyncio
    async def test_persona_call_amulet_upsell_and_mix_mode_hints_rate_limits(self):
        ai_manager._LAST_PERSONA_CALL_HINT_TS.clear()
        ai_manager._LAST_AMULET_UPSELL_HINT_TS.clear()
        ai_manager._LAST_AMULET_MODE_HINT_TS.clear()
        ai_manager._AMULET_MIX_TRIGGER_COUNT.clear()

        bot = AsyncMock()
        t0 = 1_767_225_600.0

        # 1. Secondary persona roast on non-amulet user -> both persona_call and amulet_upsell
        sent1 = await ai_manager._maybe_send_post_reply_dm_hints(
            bot, 50001, "b", persona_id="oldfag_2007", persona_title="Олдфаг-2007",
            has_amulet=False, is_roast=True, now=t0,
        )
        assert sent1 == ["persona_call", "amulet_upsell"]
        assert bot.send_message.await_count == 2
        upsell_kb = bot.send_message.call_args_list[1].kwargs["reply_markup"]
        assert upsell_kb.inline_keyboard[0][0].callback_data == "shop_buy_cyberchad_amulet"

        # Within 48h -> both suppressed
        sent2 = await ai_manager._maybe_send_post_reply_dm_hints(
            bot, 50001, "b", persona_id="waifu", persona_title="Кибервайфу",
            has_amulet=False, is_roast=True, now=t0 + 3600,
        )
        assert sent2 == []

        # After 49h -> amulet_upsell repeats, persona_call still suppressed (<7d)
        sent3 = await ai_manager._maybe_send_post_reply_dm_hints(
            bot, 50001, "b", persona_id="waifu", persona_title="Кибервайфу",
            has_amulet=False, is_roast=True, now=t0 + 49 * 3600,
        )
        assert sent3 == ["amulet_upsell"]

        # 2. Amulet owner stuck on 'mix' -> triggers only on 3rd call, then 72h cooldown
        owner = 50002
        for idx in (1, 2):
            s = await ai_manager._maybe_send_post_reply_dm_hints(
                bot, owner, "b", persona_id="cyberchad", persona_title="Киберчед",
                has_amulet=True, is_roast=False, amulet_mode="mix", now=t0 + idx,
            )
            assert s == []

        s3 = await ai_manager._maybe_send_post_reply_dm_hints(
            bot, owner, "b", persona_id="cyberchad", persona_title="Киберчед",
            has_amulet=True, is_roast=False, amulet_mode="mix", now=t0 + 3,
        )
        assert s3 == ["amulet_mix_mode"]
        mode_kb = bot.send_message.call_args_list[-1].kwargs["reply_markup"]
        cbs = [btn.callback_data for row in mode_kb.inline_keyboard for btn in row]
        assert cbs == ["amulet_mode:kneel", "amulet_mode:based", "amulet_mode:serious"]

        s4 = await ai_manager._maybe_send_post_reply_dm_hints(
            bot, owner, "b", persona_id="cyberchad", persona_title="Киберчед",
            has_amulet=True, is_roast=False, amulet_mode="mix", now=t0 + 3600,
        )
        assert s4 == []

        # Non-mix owner never gets mix hint
        s5 = await ai_manager.maybe_send_persona_dm_hints(
            bot, 50003, "b", persona_id="cyberchad", persona_title="Киберчед",
            has_amulet=True, is_roast=False, amulet_mode="serious", now=t0,
        )
        assert s5 == []

        # Verify ironic non-racketeering copy in upsell message
        upsell_txt = bot.send_message.call_args_list[1].args[1].lower()
        assert "бесплатно" in upsell_txt
        assert "не коллектор" in upsell_txt

    @pytest.mark.asyncio
    async def test_persona_dm_hints_skip_isolated_optout_shadow_muted_and_forbidden(self, caplog):
        from aiogram.exceptions import TelegramForbiddenError
        from aiogram.methods import SendMessage

        ai_manager._LAST_PERSONA_CALL_HINT_TS.clear()
        ai_manager._LAST_AMULET_UPSELL_HINT_TS.clear()
        shared_state.board_data.setdefault("b", {})["user_settings"] = {
            60001: {"is_isolated": True},
            60002: {"disable_ai_roasts": True},
        }
        shared_state.board_data["b"]["shadow_mutes"] = {
            60003: time.time() + 3600,
        }
        bot = AsyncMock()
        try:
            for uid in (60001, 60002, 60003):
                res = await ai_manager.maybe_send_persona_dm_hints(
                    bot, uid, "b", persona_id="waifu", persona_title="Кибервайфу",
                    has_amulet=False, is_roast=True, check_db=False,
                )
                assert res == []
            bot.send_message.assert_not_awaited()

            # DB-level shadow_muted skip
            with patch("common.database.is_shadow_muted", new_callable=AsyncMock, return_value=True), \
                 patch("ai_manager._load_isolated_user_ids", new_callable=AsyncMock, return_value=set()):
                res_db_sm = await ai_manager.maybe_send_persona_dm_hints(
                    bot, 60004, "b", persona_id="waifu", persona_title="Кибервайфу",
                    has_amulet=False, is_roast=True, check_db=True,
                )
            assert res_db_sm == []
            bot.send_message.assert_not_awaited()

            # TelegramForbiddenError swallowed silently without WARNING logs
            bot.send_message.side_effect = TelegramForbiddenError(
                method=SendMessage(chat_id=60005, text="hi"),
                message="Forbidden: bot was blocked by the user",
            )
            with caplog.at_level(logging.WARNING):
                res_fb = await ai_manager.maybe_send_persona_dm_hints(
                    bot, 60005, "b", persona_id="waifu", persona_title="Кибервайфу",
                    has_amulet=False, is_roast=True, check_db=False,
                )
            assert res_fb == []
            assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        finally:
            shared_state.board_data["b"]["user_settings"] = {}
            shared_state.board_data["b"].pop("shadow_mutes", None)

    def test_amulet_sticky_shuffle_bag_covers_all_four_groups_20_runs(self):
        for _ in range(20):
            for mode in ("adoration", "defense"):
                ai_manager._USER_AMULET_STICKY_GROUP.clear()
                chosen = [
                    ai_manager.select_cyberchad_amulet_mood(
                        board_id="b", mode=mode, preferred_group="mix", user_id=777123
                    )["group"]
                    for _ in range(40)
                ]
                assert set(chosen) == {"kneel", "based", "serious", "grudge"}
                runs = []
                for g in chosen:
                    if runs and runs[-1][0] == g:
                        runs[-1] = (g, runs[-1][1] + 1)
                    else:
                        runs.append((g, 1))
                for i in range(1, len(runs)):
                    assert runs[i][0] != runs[i - 1][0]
                for _, length in runs[:-1]:
                    assert length in (3, 4)

    @pytest.mark.asyncio
    async def test_digest_commentary_prompt_includes_current_year(self, monkeypatch):
        from datetime import datetime as _dt, timezone as _tz
        stats = daily_digest.DailyReactionStats(
            digest_date="2027-01-01",
            start_ts=1767225600.0,
            end_ts=1767312000.0,
            total_posts=10,
            total_reactions=20,
            based_op_id=12345,
            based_op_reactions=5,
        )
        captured: dict[str, str] = {}

        async def _fake_llm(prompt, text_dump, **kwargs):
            captured["prompt"] = prompt
            return json.dumps({"based_op": "Нормальный заход."})

        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        with patch("summarize.dispatch_llm_completion", side_effect=_fake_llm):
            out = await daily_digest.generate_digest_commentary(stats)
        assert out["based_op"] == "Нормальный заход."
        assert f"Текущий год: {_dt.now(_tz.utc).year}" in captured["prompt"]
        assert "НЕ упоминай 2023/2024 как текущий год" in captured["prompt"]
