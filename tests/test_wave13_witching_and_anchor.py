# -*- coding: utf-8 -*-
"""
Wave 13 tests & user simulations:
- Witching Hour: GlobalStats schedule persistence (key/value), prod board_data['users'] recipients,
  real non-colliding post_num via create_post, Zalgo <= 3800 cap, NYE Moroz & regular fallbacks,
  global/board cooldown anti-looping, create_post failure abort, and structured logger diagnostics.
- Anchor: disable_ai_roasts=1 opt-out (RAM + cross-board SQLite), immunity banner filtering,
  late race guard before TTS, voice_profile tier logging (no UnboundLocalError / wrong key),
  and /sex/ quiet-board trigger threshold (5 vs /b/ 10, MSG_INTERVAL=90 preserved).
"""
from __future__ import annotations

import json
import logging
import unicodedata
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import anchor_bot
import common.cyberchad_coordinator as coordinator
import common.database as cdb
import common.persona_memory as persona_memory
import common.persona_roster as persona_roster
import common.tts_engine as tts_engine
import shared_state
import witching_hour

MSK = timezone(timedelta(hours=3))


def _strip_combining(text: str) -> str:
    return "".join(ch for ch in text if unicodedata.category(ch) != "Mn")


@pytest.fixture(autouse=True)
def _reset_wave13_state():
    old_start = witching_hour.witching_hour_start_ts
    old_end = witching_hour.witching_hour_end_ts
    old_any = witching_hour._last_any_ghost_ts
    witching_hour._last_ghost_post_ts.clear()
    witching_hour._last_any_ghost_ts = 0.0
    witching_hour.witching_hour_start_ts = 0.0
    witching_hour.witching_hour_end_ts = 0.0

    anchor_bot._msg_counter.clear()
    anchor_bot._last_anchor_ts.clear()
    anchor_bot._last_silence_backoff_ts.clear()
    anchor_bot._last_silence_backoff_sec.clear()
    anchor_bot._hourly_count.clear()
    anchor_bot._in_flight_ts.clear()
    anchor_bot._SEEDED_BOARDS.clear()
    coordinator.clear_coordinator_state()
    persona_memory.clear_memory_cache()
    shared_state.messages_storage.clear()
    shared_state.post_to_messages.clear()
    shared_state.board_data.pop("b", None)
    shared_state.board_data.pop("sex", None)
    yield
    witching_hour.witching_hour_start_ts = old_start
    witching_hour.witching_hour_end_ts = old_end
    witching_hour._last_any_ghost_ts = old_any
    witching_hour._last_ghost_post_ts.clear()

    anchor_bot._msg_counter.clear()
    anchor_bot._last_anchor_ts.clear()
    anchor_bot._last_silence_backoff_ts.clear()
    anchor_bot._last_silence_backoff_sec.clear()
    anchor_bot._hourly_count.clear()
    anchor_bot._in_flight_ts.clear()
    anchor_bot._SEEDED_BOARDS.clear()
    coordinator.clear_coordinator_state()
    persona_memory.clear_memory_cache()
    shared_state.messages_storage.clear()
    shared_state.post_to_messages.clear()
    shared_state.board_data.pop("b", None)
    shared_state.board_data.pop("sex", None)


class TestWitchingHourWave13:
    @pytest.mark.asyncio
    async def test_schedule_persists_and_restores_across_restart_via_global_stats(self, isolated_test_db):
        start_dt = datetime(2026, 12, 31, 2, 6, 0, tzinfo=MSK)
        end_dt = start_dt + timedelta(hours=1)
        saved = await witching_hour._save_persisted_schedule(
            "2026-12-31",
            start_dt.timestamp(),
            end_dt.timestamp(),
            db=isolated_test_db,
        )
        assert saved is True

        restored = await witching_hour._load_persisted_schedule("2026-12-31", db=isolated_test_db)
        assert restored == (start_dt.timestamp(), end_dt.timestamp())

        # Different date returns None
        assert await witching_hour._load_persisted_schedule("2027-01-01", db=isolated_test_db) is None

        # Simulate bot restart inside the 02:06-03:06 MSK window with random.randint rigged to 55
        async def _fake_get_pool():
            return isolated_test_db

        restart_now_utc = datetime(2026, 12, 30, 23, 30, 0, tzinfo=timezone.utc)  # 02:30 MSK on 2026-12-31
        import asyncio
        with patch("common.db_pool.get_pool", side_effect=_fake_get_pool), \
             patch("witching_hour.datetime") as mock_dt, \
             patch("witching_hour.random.randint", return_value=55), \
             patch("witching_hour.asyncio.sleep", side_effect=asyncio.CancelledError):
            mock_dt.now.return_value = restart_now_utc
            mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
            with pytest.raises(asyncio.CancelledError):
                await witching_hour.witching_hour_scheduler()

        assert witching_hour.witching_hour_start_ts == start_dt.timestamp()
        assert witching_hour.witching_hour_end_ts == end_dt.timestamp()

        # Corrupted out-of-window row in GlobalStats is rejected safely
        bad_start = datetime(2026, 12, 31, 15, 0, 0, tzinfo=MSK).timestamp()
        await isolated_test_db.execute(
            "INSERT INTO GlobalStats (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (
                witching_hour.WITCHING_SCHEDULE_STAT_KEY,
                json.dumps({"date_msk": "2026-12-31", "start_ts": bad_start, "end_ts": bad_start + 3600}),
            ),
        )
        assert await witching_hour._load_persisted_schedule("2026-12-31", db=isolated_test_db) is None

    def test_extract_board_recipients_prod_and_legacy_shapes(self):
        assert witching_hour._extract_board_recipients(
            {"users": {"active": {101, 202, 0, False, "303"}, "banned": {202}}}
        ) == {101, 303}
        assert witching_hour._extract_board_recipients({"recipients": {11, 22, 0}}) == {11, 22}
        assert witching_hour._extract_board_recipients({"recipients": set(), "users": {"active": {1}}}) == set()
        assert witching_hour._extract_board_recipients({"users": {"active": {202}, "banned": {202}}}) == set()
        assert witching_hour._extract_board_recipients({}) == set()
        assert witching_hour._extract_board_recipients(None) == set()

    def test_apply_zalgo_caps_length_and_preserves_cyrillic(self):
        giant = "Проклятый сервер в подвале гудит до утра. " * 250  # > 10,000 chars
        assert len(giant) > 10_000
        corrupted_giant = witching_hour.apply_zalgo(giant)
        assert len(corrupted_giant) <= witching_hour.ZALGO_MAX_LEN
        assert _strip_combining(corrupted_giant) == giant[: witching_hour.ZALGO_MAX_LEN]

        medium = "Ночь в серверной 2007 года." * 30
        corrupted_med = witching_hour.apply_zalgo(medium)
        assert len(corrupted_med) <= witching_hour.ZALGO_MAX_LEN
        assert _strip_combining(corrupted_med) == medium

        # Explicit small cap respected
        tiny = witching_hour.apply_zalgo("Привет мир", max_len=12)
        assert len(tiny) <= 12

    @pytest.mark.asyncio
    async def test_ghost_tick_uses_prod_users_reserves_real_post_num_and_logs(
        self, isolated_test_db, caplog, monkeypatch
    ):
        monkeypatch.setenv("NY_EVENT_ENABLED", "0")
        live_pnum = await cdb.create_post(
            author_id=555001,
            board_id="b",
            content={"type": "text", "text": "Живой ночной пост"},
            timestamp=1794699000.0,
            stream="ru",
        )
        assert live_pnum is not None and live_pnum > 0

        night_ts = datetime(2026, 11, 15, 2, 30, 0, tzinfo=MSK).timestamp()
        header_mock = AsyncMock(return_value="SYS_HDR")
        send_mock = AsyncMock()
        fake_main = SimpleNamespace(
            board_data={
                "b": {"users": {"active": {101, 202}, "banned": {202}}},
            },
            state={"post_counter": live_pnum},
            format_header=header_mock,
            send_message_to_users=send_mock,
            BroadcastConfig=shared_state.BroadcastConfig,
            get_board_chunk=AsyncMock(return_value="анон пишет про старый кулер"),
        )

        async def _fake_get_pool():
            return isolated_test_db

        fake_cfg = {
            "b": {"token": "fake_b_tok"},
            "sex": {"token": "fake_sex_tok"},
            "biz": {"token": None},
        }
        bot_b = AsyncMock(token="fake_b_tok")
        bot_sex = AsyncMock(token="fake_sex_tok")
        bots_dict = {"b": bot_b, "sex": bot_sex}

        caplog.set_level(logging.INFO, logger="witching_hour")
        with patch.dict("common.board_config.BOARD_CONFIG", fake_cfg, clear=False), \
             patch("common.db_pool.get_pool", side_effect=_fake_get_pool), \
             patch("witching_hour.time.time", return_value=night_ts), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.02), \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, side_effect=RuntimeError("llm down")):
            posted = await witching_hour._run_ghost_tick(bot_b, _main=fake_main)

        assert posted is True
        cfg = send_mock.call_args.args[0]
        assert cfg.recipients == {101}  # banned 202 excluded
        ghost_pnum = cfg.content["post_num"]
        assert ghost_pnum > live_pnum  # real non-colliding DB post_num
        assert cfg.content["is_system_message"] is True
        assert cfg.content["is_ai"] is True
        assert cfg.content["is_shadow"] == 0
        assert len(cfg.content["text"]) <= witching_hour.ZALGO_MAX_LEN
        assert _strip_combining(cfg.content["text"]) in witching_hour.WITCHING_HOUR_CREEPY_PASTAS
        assert header_mock.call_args.kwargs["is_system"] is True
        assert ghost_pnum in shared_state.messages_storage
        assert shared_state.state["post_counter"] >= ghost_pnum

        # Verify persisted DB JSON content marks ghost as AI + system so digest/mimicry/anchor ignore it
        async with isolated_test_db.execute(
            "SELECT author_id, content FROM Posts WHERE post_num = ?", (ghost_pnum,)
        ) as cur:
            db_row = await cur.fetchone()
        assert db_row is not None
        assert db_row[0] == 0
        db_content = json.loads(db_row[1])
        assert db_content["is_ai"] is True
        assert db_content["is_system_message"] is True
        assert db_content["is_shadow"] == 0
        assert coordinator.is_ai_authored_post({"author_id": db_row[0], "content": db_content}) is True
        from reaction_mimicry_worker import _is_excluded_ai_or_system_post
        assert _is_excluded_ai_or_system_post({"author_id": db_row[0], "content": db_content}) is True
        import daily_digest
        assert daily_digest.is_eligible_human_author(db_row[0]) is False

        # Diagnostics emitted via logger.info (not bare print)
        assert any(
            f"post_num={ghost_pnum}" in r.message
            and "recipients_count=1" in r.message
            and "active_boards=1" in r.message
            and "fallback=True" in r.message
            for r in caplog.records
        )

        # Anti-loop cooldowns: +60s blocked globally, +421s blocked per-board on 'b', allowed on 'sex'
        with patch.dict("common.board_config.BOARD_CONFIG", fake_cfg, clear=False), \
             patch("common.db_pool.get_pool", side_effect=_fake_get_pool), \
             patch("witching_hour.time.time", return_value=night_ts + 60.0), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.02):
            assert await witching_hour._run_ghost_tick(bot_b, _main=fake_main) is False

        with patch.dict("common.board_config.BOARD_CONFIG", fake_cfg, clear=False), \
             patch("common.db_pool.get_pool", side_effect=_fake_get_pool), \
             patch("witching_hour.time.time", return_value=night_ts + 421.0), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.02):
            assert await witching_hour._run_ghost_tick(bot_b, _main=fake_main) is False

        fake_main.board_data["sex"] = {"users": {"active": {303}, "banned": set()}}
        fake_main.board_data["biz"] = {"users": {"active": {401, 402, 403}, "banned": set()}}
        with patch.dict("common.board_config.BOARD_CONFIG", fake_cfg, clear=False), \
             patch("common.db_pool.get_pool", side_effect=_fake_get_pool), \
             patch("witching_hour.time.time", return_value=night_ts + 421.0), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.02), \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value="Шепот из шкафа"):
            assert await witching_hour._run_ghost_tick(bots_dict, _main=fake_main) is True
        assert send_mock.call_args.args[0].board_id == "sex"
        assert send_mock.call_args.args[0].bot_instance is bot_sex
        assert send_mock.call_args.args[0].content["post_num"] > ghost_pnum

    @pytest.mark.asyncio
    async def test_ghost_tick_aborts_on_empty_board_data_and_create_post_failure(self, caplog, monkeypatch):
        night_ts = datetime(2026, 12, 31, 2, 45, 0, tzinfo=MSK).timestamp()
        monkeypatch.setenv("NY_EVENT_ENABLED", "1")
        monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
        monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
        caplog.set_level(logging.INFO, logger="witching_hour")

        fake_cfg = {"b": {"token": "fake_b_tok"}, "biz": {"token": None}}
        bot_b = AsyncMock(token="fake_b_tok")

        empty_main = SimpleNamespace(board_data={})
        with patch.dict("common.board_config.BOARD_CONFIG", fake_cfg, clear=False), \
             patch("witching_hour.time.time", return_value=night_ts), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.01):
            assert await witching_hour._run_ghost_tick(bot_b, _main=empty_main) is False
        assert any("error=empty_board_data" in r.message for r in caplog.records)

        send_mock = AsyncMock()
        valid_main = SimpleNamespace(
            board_data={"b": {"users": {"active": {101}, "banned": set()}}},
            state={"post_counter": 50},
            format_header=AsyncMock(return_value="HDR"),
            send_message_to_users=send_mock,
            BroadcastConfig=shared_state.BroadcastConfig,
            get_board_chunk=AsyncMock(return_value="контекст"),
        )
        giant_llm = "А" * 9000
        with patch.dict("common.board_config.BOARD_CONFIG", fake_cfg, clear=False), \
             patch("witching_hour.time.time", return_value=night_ts), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.01), \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value=giant_llm), \
             patch("common.database.create_post", new_callable=AsyncMock, return_value=None):
            assert await witching_hour._run_ghost_tick(bot_b, _main=valid_main) is False
        send_mock.assert_not_awaited()
        assert any("reserve_post_num:create_post_returned_none" in r.message for r in caplog.records)

        # Now succeed with giant NYE text -> prefix + zalgo stays <= 3800 (< 4096)
        with patch.dict("common.board_config.BOARD_CONFIG", fake_cfg, clear=False), \
             patch("witching_hour.time.time", return_value=night_ts), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.01), \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value=giant_llm), \
             patch("common.database.create_post", new_callable=AsyncMock, return_value=999):
            assert await witching_hour._run_ghost_tick(bot_b, _main=valid_main) is True
        cfg = send_mock.call_args.args[0]
        assert cfg.content["post_num"] == 999
        assert "ПЬЯНЫЙ ДЕД МОРОЗ" in cfg.content["text"]
        assert len(cfg.content["text"]) <= witching_hour.ZALGO_MAX_LEN

    @pytest.mark.asyncio
    async def test_ghost_tick_skips_tokenless_board(self, caplog):
        night_ts = datetime(2026, 11, 15, 2, 30, 0, tzinfo=MSK).timestamp()
        fake_cfg = {"b": {"token": "fake_b_tok"}, "biz": {"token": None}}
        bot_b = AsyncMock(token="fake_b_tok")
        send_mock = AsyncMock()
        biz_only_main = SimpleNamespace(
            board_data={"biz": {"users": {"active": {10, 11, 12}, "banned": set()}}},
            state={"post_counter": 50},
            format_header=AsyncMock(return_value="HDR"),
            send_message_to_users=send_mock,
            BroadcastConfig=shared_state.BroadcastConfig,
            get_board_chunk=AsyncMock(return_value="контекст"),
        )
        caplog.set_level(logging.INFO, logger="witching_hour")
        with patch.dict("common.board_config.BOARD_CONFIG", fake_cfg, clear=False), \
             patch("witching_hour.time.time", return_value=night_ts), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.01):
            assert await witching_hour._run_ghost_tick({"b": bot_b}, _main=biz_only_main) is False
        send_mock.assert_not_awaited()
        assert any("error=no_eligible_boards" in r.message for r in caplog.records)


class TestAnchorWave13OptOutImmunityProfileAndSexBoard:
    @pytest.mark.asyncio
    async def test_disable_ai_roasts_cross_board_db_and_ram_block_before_llm(self, isolated_test_db):
        opted_out_uid = 5780136258
        await cdb.add_or_activate_user(opted_out_uid, "b")
        await cdb.add_or_activate_user(opted_out_uid, "sex")
        # User disabled AI roasts on /b/, while /sex/ row stayed default 0
        await cdb.update_user_settings_db(opted_out_uid, "b", disable_ai_roasts=1)

        shared_state.messages_storage[2001] = {
            "board_id": "sex",
            "author_id": opted_out_uid,
            "content": {"type": "text", "text": "Ищу нормальный карбюратор в гаражах на зиму."},
        }
        ctx = (
            "=== [БЛОК 3: ИСТОРИЯ ЧАТА] ===\n"
            "• >>2001 Анон [a1b2]: Ищу нормальный карбюратор в гаражах на зиму.\n"
        )

        async def _fake_get_pool():
            return isolated_test_db

        with patch("common.db_pool.get_pool", side_effect=_fake_get_pool), \
             patch("anchor_bot.asyncio.sleep", new_callable=AsyncMock) as mock_sleep, \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock) as mock_llm, \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_post:
            eligible, reason = await anchor_bot._filter_eligible_worthy_candidates(
                "sex", {2001: "Ищу нормальный карбюратор в гаражах на зиму."}, in_test_env=True
            )
            assert eligible == {}
            assert reason == "disable_ai_roasts"

            ok = await anchor_bot.fire_anchor_post(
                AsyncMock(), "sex", "ru", ctx, persona=persona_roster.PERSONA_ROSTER["cyberchad"]
            )

        assert ok is False
        mock_sleep.assert_not_awaited()
        mock_llm.assert_not_awaited()
        mock_post.assert_not_awaited()

        # RAM user_settings alone also blocks even without DB
        shared_state.board_data["b"]["user_settings"][555999] = {"disable_ai_roasts": True}
        assert await anchor_bot._author_disabled_ai_roasts(555999, "b", in_test_env=True) is True

    @pytest.mark.asyncio
    async def test_disable_ai_roasts_race_guard_aborts_before_tts(self):
        shared_state.messages_storage[2010] = {
            "board_id": "b",
            "author_id": 777123,
            "content": {"type": "text", "text": "Купил старый генератор на дачу и чиню карбюратор."},
        }
        ctx = (
            "=== [БЛОК 3: ИСТОРИЯ ЧАТА] ===\n"
            "• >>2010 Анон [a1b2]: Купил старый генератор на дачу и чиню карбюратор.\n"
        )
        calls = 0

        async def _toggle_opt_out(uid, board_id, *, in_test_env=False):
            nonlocal calls
            calls += 1
            return calls >= 3

        llm_json = json.dumps(
            {"reply": True, "target_post_num": 2010, "text": "Генератор с карбюратором сам себя не починит."},
            ensure_ascii=False,
        )
        with patch("anchor_bot._author_disabled_ai_roasts", side_effect=_toggle_opt_out), \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value=llm_json), \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock) as mock_tts, \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_post:
            ok = await anchor_bot.fire_anchor_post(
                AsyncMock(), "b", "ru", ctx, persona=persona_roster.PERSONA_ROSTER["cyberchad"]
            )

        assert ok is False
        mock_tts.assert_not_awaited()
        mock_post.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_immunity_banner_filtered_out_of_eligible_candidates(self):
        banner = "🛡 Автор поста #2020 имеет временный иммунитет от наездов."
        shared_state.messages_storage[2020] = {
            "board_id": "b",
            "author_id": 123456,
            "content": {"type": "text", "text": banner},
        }
        eligible, reason = await anchor_bot._filter_eligible_worthy_candidates(
            "b", {2020: banner}, in_test_env=True
        )
        assert eligible == {}
        assert reason == "system_banner_only"

    @pytest.mark.asyncio
    async def test_success_log_prints_real_profile_tier_and_handles_patched_reply_helper(self, capsys):
        ctx = (
            "=== [БЛОК 3: ИСТОРИЯ ЧАТА] ===\n"
            "• >>2030 Анон [a1b2]: Купил старый генератор на дачу и ищу карбюратор.\n"
        )
        short_profile = dict(coordinator.VOICE_LENGTH_PROFILES["short_10s"])
        llm_json = json.dumps(
            {"reply": True, "target_post_num": 2030, "text": "Карбюратор на генератор в гараже сгнил ещё летом."},
            ensure_ascii=False,
        )

        async def _fake_synth(*args, **kwargs):
            return (
                b"OggS" + b"\x00" * 120,
                tts_engine.CYBERCHAD_PRESETS["classic"],
                "gemini:gemini-3.8-flash-tts:Algenib",
            )

        with patch("anchor_bot.pick_voice_length_profile", return_value=short_profile), \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value=llm_json), \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", side_effect=_fake_synth), \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock):
            ok = await anchor_bot.fire_anchor_post(
                AsyncMock(), "b", "ru", ctx, persona=persona_roster.PERSONA_ROSTER["cyberchad"]
            )
        assert ok is True
        out = capsys.readouterr().out
        assert "profile=short_10s" in out
        assert "tts=gemini:gemini-3.8-flash-tts:Algenib" in out
        assert "bytes=124" in out

        # Patched generate_anchor_reply must not raise UnboundLocalError on missing `decision`
        coordinator.clear_coordinator_state()
        with patch(
            "anchor_bot.generate_anchor_reply",
            new_callable=AsyncMock,
            return_value="Карбюратор на генератор сам себя не починит.",
        ), \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", side_effect=_fake_synth), \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock):
            ok2 = await anchor_bot.fire_anchor_post(
                AsyncMock(), "b", "ru", ["Купил старый генератор на дачу и ищу карбюратор."]
            )
        assert ok2 is True
        out2 = capsys.readouterr().out
        assert "profile=default" in out2

    def test_sex_quiet_board_threshold_vs_b_and_active_burst(self):
        base = 1_700_000_000.0
        # Cold /sex/ board (like after restart): 4 posts False, 5th post True
        with patch("anchor_bot.time.time", return_value=base):
            for _ in range(4):
                assert anchor_bot.anchor_tick("sex") is False
            assert anchor_bot.anchor_tick("sex") is True
            anchor_bot._in_flight_ts.pop("sex", None)
            anchor_bot._record_anchor_success("sex", now=base)

        # Active burst on /sex/ (within 60 min): still requires full MSG_INTERVAL=90
        with patch("anchor_bot.time.time", return_value=base + 1801.0):
            for _ in range(89):
                assert anchor_bot.anchor_tick("sex") is False
            assert anchor_bot.anchor_tick("sex") is True

        # /b/ keeps quiet threshold = 10
        with patch("anchor_bot.time.time", return_value=base):
            for _ in range(9):
                assert anchor_bot.anchor_tick("b") is False
            assert anchor_bot.anchor_tick("b") is True

    @pytest.mark.asyncio
    async def test_cold_start_sqlite_is_isolated_blocks_anchor_without_ram_cache(self, isolated_test_db):
        iso_uid = 5780139999
        await cdb.add_or_activate_user(iso_uid, "b")
        await cdb.add_or_activate_user(iso_uid, "sex")
        # User enabled /isolation on /b/ only; RAM user_settings is empty after restart
        await cdb.update_user_settings_db(iso_uid, "b", is_isolated=1)
        shared_state.board_data.pop("sex", None)

        shared_state.messages_storage[2040] = {
            "board_id": "sex",
            "author_id": iso_uid,
            "content": {"type": "text", "text": "Ищу нормальный карбюратор в гаражах на зиму."},
        }

        async def _fake_get_pool():
            return isolated_test_db

        with patch("common.db_pool.get_pool", side_effect=_fake_get_pool):
            eligible, reason = await anchor_bot._filter_eligible_worthy_candidates(
                "sex", {2040: "Ищу нормальный карбюратор в гаражах на зиму."}, in_test_env=True
            )
        assert eligible == {}
        assert reason == "disable_ai_roasts"

    @pytest.mark.asyncio
    async def test_stale_target_older_than_40min_skipped_on_dead_night(self):
        now = 1_700_000_000.0
        shared_state.messages_storage[2050] = {
            "board_id": "sex",
            "author_id": 600001,
            "timestamp": now - (anchor_bot.TARGET_MAX_AGE_SEC + 60.0),
            "content": {"type": "text", "text": "Древний пост про зимнюю резину на жигуль."},
        }
        eligible, reason = await anchor_bot._filter_eligible_worthy_candidates(
            "sex",
            {2050: "Древний пост про зимнюю резину на жигуль."},
            in_test_env=True,
            now=now,
        )
        assert eligible == {}
        assert reason == "stale_targets_only"

        # Mix: stale 2050 dropped, fresh 2051 kept
        shared_state.messages_storage[2051] = {
            "board_id": "sex",
            "author_id": 600002,
            "timestamp": now - 120.0,
            "content": {"type": "text", "text": "Свежий пост про карбюратор в гараже."},
        }
        eligible_mix, reason_mix = await anchor_bot._filter_eligible_worthy_candidates(
            "sex",
            {
                2050: "Древний пост про зимнюю резину на жигуль.",
                2051: "Свежий пост про карбюратор в гараже.",
            },
            in_test_env=True,
            now=now,
        )
        assert set(eligible_mix.keys()) == {2051}
        assert reason_mix == "ok"

    @pytest.mark.asyncio
    async def test_tts_error_uses_short_60s_backoff_not_480s_smart_silence(self):
        base = 1_700_000_000.0
        anchor_bot._msg_counter["sex"] = 90
        anchor_bot._last_anchor_ts["sex"] = base - 2000.0
        with patch("anchor_bot.time.time", return_value=base), \
             patch("anchor_bot.generate_anchor_reply", new_callable=AsyncMock, return_value="Базированный ответ про карбюратор"), \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock, side_effect=TimeoutError("tts 429")):
            ok = await anchor_bot.fire_anchor_post(AsyncMock(), "sex", "ru", ["Пост про карбюратор"])
        assert ok is False
        assert anchor_bot._last_silence_backoff_sec["sex"] == anchor_bot.TTS_ERROR_BACKOFF_SEC == 60.0

        # Blocked inside 60s retry guard (prevents immediate storm)
        with patch("anchor_bot.time.time", return_value=base + 30.0):
            assert anchor_bot.anchor_tick("sex") is False
        # Retries after 61s (NOT forced to wait 480s!)
        with patch("anchor_bot.time.time", return_value=base + 61.0):
            assert anchor_bot.anchor_tick("sex") is True
