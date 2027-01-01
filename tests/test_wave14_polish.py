# -*- coding: utf-8 -*-
"""Wave 14 polish & engagement regression tests."""
from __future__ import annotations

import ast
import asyncio
import datetime as real_dt
import pathlib
import re
from datetime import timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import Bot
from aiogram.filters import Command
from aiogram.types import (
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    User,
)

import main
import summarize
from common import config as common_config

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _read_main_src() -> str:
    return (ROOT / "main.py").read_text(encoding="utf-8")


# =============================================================================
# 1. wave13_combat_buff_announcer one-shot whitelist in _run_background_task
# =============================================================================

@pytest.mark.asyncio
async def test_wave13_combat_buff_announcer_exits_cleanly_without_restart(capsys):
    calls = 0

    async def _one_shot():
        nonlocal calls
        calls += 1

    sleep_mock = AsyncMock()
    with (
        patch.object(main, "is_shutting_down", False),
        patch.object(main, "drain_shutdown_requested", False),
        patch("asyncio.sleep", sleep_mock),
    ):
        await main._run_background_task(_one_shot, "wave13_combat_buff_announcer")

    out = capsys.readouterr().out
    assert calls == 1
    sleep_mock.assert_not_awaited()
    assert "Одноразовая фоновая задача 'wave13_combat_buff_announcer' успешно завершена." in out
    assert "неожиданно завершилась" not in out
    assert "Перезапуск" not in out


# =============================================================================
# 2. wait_for_delivery_queues_to_drain durable queue stall exit
# =============================================================================

@pytest.mark.asyncio
async def test_wait_for_delivery_queues_to_drain_exits_promptly_on_durable_stall(capsys):
    clock = [1000.0]

    async def _fake_sleep(sec):
        clock[0] += float(sec)

    warn_mock = MagicMock()
    with (
        patch.object(common_config, "BOT_DURABLE_DELIVERY_QUEUE", True),
        patch.object(main, "_delivery_queue_counts", return_value={"b": 90}),
        patch.object(main, "current_deliveries", {}),
        patch.object(main.time, "time", side_effect=lambda: clock[0]),
        patch.object(main.runtime_logger, "warning", warn_mock),
        patch("asyncio.sleep", side_effect=_fake_sleep),
    ):
        result = await main.wait_for_delivery_queues_to_drain(timeout_sec=120.0, log_interval_sec=15.0)

    out = capsys.readouterr().out
    elapsed = clock[0] - 1000.0
    assert result is False
    assert elapsed == 10.0, f"Expected prompt durable stall exit at 10.0s, got {elapsed}s"
    assert "in_flight empty and queue stalled at 90 items (durable queue persists them)" in out
    assert any(
        "controlled_stop_drain_stalled_durable" in str(call.args[0])
        for call in warn_mock.call_args_list
    )


@pytest.mark.asyncio
async def test_wait_for_delivery_queues_to_drain_resets_stall_when_draining_or_in_flight():
    # Case A: Queue decreases once at t=5 (90 -> 89) then stalls -> exits at t=15 (not t=10)
    clock_a = [2000.0]

    def _counts_shrinking():
        return {"b": 90 if clock_a[0] < 2005.0 else 89}

    async def _sleep_a(sec):
        clock_a[0] += float(sec)

    with (
        patch.object(common_config, "BOT_DURABLE_DELIVERY_QUEUE", True),
        patch.object(main, "_delivery_queue_counts", side_effect=_counts_shrinking),
        patch.object(main, "current_deliveries", {}),
        patch.object(main.time, "time", side_effect=lambda: clock_a[0]),
        patch("asyncio.sleep", side_effect=_sleep_a),
    ):
        res_a = await main.wait_for_delivery_queues_to_drain(timeout_sec=120.0, log_interval_sec=30.0)

    assert res_a is False
    assert clock_a[0] - 2000.0 == 15.0

    # Case B: BOT_DURABLE_DELIVERY_QUEUE=False waits until full deadline
    clock_b = [3000.0]

    async def _sleep_b(sec):
        clock_b[0] += float(sec)

    with (
        patch.object(common_config, "BOT_DURABLE_DELIVERY_QUEUE", False),
        patch.object(main, "_delivery_queue_counts", return_value={"b": 5}),
        patch.object(main, "current_deliveries", {}),
        patch.object(main.time, "time", side_effect=lambda: clock_b[0]),
        patch("asyncio.sleep", side_effect=_sleep_b),
    ):
        res_b = await main.wait_for_delivery_queues_to_drain(timeout_sec=25.0, log_interval_sec=15.0)

    assert res_b is False
    assert clock_b[0] - 3000.0 == 25.0

    # Case C: Non-empty in_flight prevents early stall exit while active delivery runs
    clock_c = [4000.0]

    async def _sleep_c_mut(sec):
        clock_c[0] += float(sec)
        if clock_c[0] >= 4008.0:
            main.current_deliveries.clear()

    with (
        patch.object(common_config, "BOT_DURABLE_DELIVERY_QUEUE", True),
        patch.object(main, "_delivery_queue_counts", return_value={"b": 10}),
        patch.object(main, "current_deliveries", {"b": 123}),
        patch.object(main.time, "time", side_effect=lambda: clock_c[0]),
        patch("asyncio.sleep", side_effect=_sleep_c_mut),
    ):
        res_c = await main.wait_for_delivery_queues_to_drain(timeout_sec=120.0, log_interval_sec=30.0)

    assert res_c is False
    assert clock_c[0] - 4000.0 == 18.0


# =============================================================================
# 3. setup_bot_commands exact 100/100 unique slots + live handler resolution
# =============================================================================

@pytest.mark.asyncio
async def test_setup_bot_commands_exact_100_unique_wave14_slots():
    # Verify AST literal list length == 100 (no hidden overflow silently sliced by [:100])
    src = _read_main_src()
    fn_match = re.search(r"async def setup_bot_commands\b.*?(?=\n(?:async )?def |\Z)", src, re.DOTALL)
    assert fn_match is not None, "setup_bot_commands not found in main.py"
    tree = ast.parse(fn_match.group(0))
    setup_fn = tree.body[0]
    assert isinstance(setup_fn, ast.AsyncFunctionDef)
    user_cmds_assign = next(
        n for n in setup_fn.body
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "user_commands" for t in n.targets)
    )
    assert isinstance(user_cmds_assign.value, ast.List)
    ast_cmd_names = []
    for elt in user_cmds_assign.value.elts:
        assert isinstance(elt, ast.Call)
        for kw in elt.keywords:
            if kw.arg == "command" and isinstance(kw.value, ast.Constant):
                ast_cmd_names.append(kw.value.value)

    assert len(ast_cmd_names) == 100, f"Expected literal user_commands length 100, got {len(ast_cmd_names)}"
    assert len(set(ast_cmd_names)) == 100, "Duplicate commands in literal user_commands list"

    mock_bot = MagicMock(spec=Bot)
    mock_bot.id = 123456789
    mock_bot.set_my_commands = AsyncMock(return_value=True)
    mock_bot.get_me = AsyncMock(
        return_value=User(id=123456789, is_bot=True, first_name="DvachBot", username="dvach_test_bot")
    )

    with patch.object(main, "ADMIN_IDS", [111222]):
        await main.setup_bot_commands({"b": mock_bot})

    by_scope: dict[type, list] = {}
    for call in mock_bot.set_my_commands.call_args_list:
        by_scope[type(call.kwargs.get("scope"))] = call.args[0]

    default_cmds = by_scope[BotCommandScopeDefault]
    private_cmds = by_scope[BotCommandScopeAllPrivateChats]
    admin_cmds = by_scope[BotCommandScopeChat]

    names = [c.command for c in default_cmds]
    assert len(default_cmds) == 100
    assert len(set(names)) == 100
    assert [c.command for c in private_cmds] == names

    name_set = set(names)
    added = {"vomit", "schizopill", "flag_ru", "flag_ua", "cure", "battle_say", "chad_hit", "generate"}
    removed = {"token", "app", "create", "threads", "getid", "sell", "craft", "quote", "anime"}
    syndicate = {
        "scout", "pickpocket", "arrest", "darknet", "heist",
        "launder", "loan", "paydebt", "repair", "bribe_cop",
    }
    chaos = {"court", "bet", "battle", "ny_gift", "amulet"}

    assert added <= name_set, f"Missing new commands: {added - name_set}"
    assert not (removed & name_set), f"Weak commands still present: {removed & name_set}"
    assert syndicate <= name_set, f"Missing syndicate commands: {syndicate - name_set}"
    assert chaos <= name_set, f"Missing chaos commands: {chaos - name_set}"
    assert "whois" not in name_set
    assert "whois" in {c.command for c in admin_cmds}

    # Verify all 8 newly surfaced commands resolve to live non-fallback handlers (no thread-spawning filter calls)
    registered_commands: set[str] = set()
    magic_resolvers: list = []

    def _collect_router_filters(router):
        if router is not main._fallback_router:
            for handler in router.message.handlers:
                for filt in handler.filters:
                    cb = filt.callback
                    if isinstance(cb, Command):
                        for c in cb.commands:
                            if isinstance(c, str):
                                registered_commands.add(c.lower())
                    elif callable(cb) and getattr(cb, "__name__", "") == "resolve" and hasattr(cb, "__self__"):
                        magic_resolvers.append(cb)
        for sub in router.sub_routers:
            _collect_router_filters(sub)

    _collect_router_filters(main.dp)

    unresolved = []
    for cmd in sorted(added):
        if cmd in registered_commands:
            continue
        sample_msg = MagicMock()
        sample_msg.text = f"/{cmd}"
        sample_msg.caption = None
        matched = False
        for resolve in magic_resolvers:
            try:
                if resolve(sample_msg):
                    matched = True
                    break
            except Exception:
                pass
        if not matched:
            unresolved.append(cmd)
    assert not unresolved, f"Unresolved newly added commands: {unresolved}"


# =============================================================================
# 4. periodic_economy_broadcast slot (10:00 UTC) & periodic_shop_broadcast promo
# =============================================================================

@pytest.mark.asyncio
async def test_periodic_economy_broadcast_slot_10_utc_no_digest_collision(capsys):
    class _FixedDt(real_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return real_dt.datetime(2027, 1, 1, 8, 0, 0, tzinfo=tz or timezone.utc)

    sleeps: list[float] = []

    async def _fake_sleep(sec):
        sleeps.append(sec)
        raise asyncio.CancelledError

    with (
        patch("datetime.datetime", _FixedDt),
        patch("asyncio.sleep", side_effect=_fake_sleep),
    ):
        with pytest.raises(asyncio.CancelledError):
            await main.periodic_economy_broadcast()

    out = capsys.readouterr().out
    assert "10:00:00 UTC" in out
    assert "12:00:00 UTC" not in out
    assert sleeps == [7200.0]

    # Check docstring reflects 10:00 UTC / 13:00 MSK and shop promo highlights buffed arsenal
    doc = main.periodic_economy_broadcast.__doc__ or ""
    assert "10:00 UTC" in doc and "13:00 MSK" in doc

    src = _read_main_src()
    start = src.index("async def periodic_shop_broadcast():")
    end = src.index("\nasync def ", start + 1)
    shop_src = src[start:end]
    for tok in ("/shit ×20", "/vomit", "/flag_ru", "/flag_ua", "/extinguish", "ВСЕ слои"):
        assert tok in shop_src, f"Missing {tok!r} in periodic_shop_broadcast"


# =============================================================================
# 5. summarize._summarize_inner dynamic current calendar year injection
# =============================================================================

@pytest.mark.asyncio
async def test_summarize_inner_injects_dynamic_year_for_summary_prompt():
    captured_sys: list[str] = []

    class _FakeDatetime:
        @classmethod
        def now(cls, tz=None):
            return real_dt.datetime(2027, 1, 1, 23, 44, 8, tzinfo=tz or timezone.utc)

    async def _fake_create(*, model, messages, **kwargs):
        captured_sys.append(messages[0]["content"])
        msg_obj = MagicMock(content="<b>Тест саммари</b> без воды.")
        choice = MagicMock(message=msg_obj)
        return MagicMock(choices=[choice])

    fake_client = MagicMock()
    fake_client.chat = MagicMock()
    fake_client.chat.completions = MagicMock()
    fake_client.chat.completions.create = AsyncMock(side_effect=_fake_create)

    fake_openai_cls = MagicMock(return_value=fake_client)
    fake_openai_cls.assert_called = MagicMock()  # Trigger is_mock_env branch in _summarize_inner

    with (
        patch.object(summarize, "datetime", _FakeDatetime),
        patch.object(summarize, "AsyncOpenAI", fake_openai_cls),
        patch.object(summarize, "_throttle_provider", AsyncMock()),
        patch.object(summarize, "_SUMMARY_CACHE", {}),
        patch.object(summarize, "_provider_cooldowns", {}),
        patch.object(summarize, "_model_cooldowns", {}),
        patch.object(summarize, "_key_cooldowns", {}),
        patch.object(summarize, "_key_model_cooldowns", {}),
        patch.object(summarize, "_key_global_cooldowns", {}),
        patch.object(summarize.agentrouter_pool, "get_all_active_tokens", return_value=["fake-ar-key"]),
        patch.object(summarize.google_pool, "get_all_active_tokens", return_value=[]),
        patch.object(summarize.groq_pool, "get_all_active_tokens", return_value=[]),
    ):
        res = await summarize._summarize_inner(
            prompt="Сделай саммари треда с юмором",
            text_dump="#1: Тестовый пост\n#2: >>1 Второй пост",
            model_preference="default",
            output_format="html",
        )

    assert res
    assert captured_sys, "Expected mocked OpenAI client to capture system_instruction"
    assert (
        "- Current calendar year is 2027: NEVER refer to 2023, 2024, or 2025 as the current year."
        in captured_sys[0]
    )

    # Non-summary JSON prompt must NOT inject summary year rule
    captured_sys.clear()
    with (
        patch.object(summarize, "datetime", _FakeDatetime),
        patch.object(summarize, "AsyncOpenAI", fake_openai_cls),
        patch.object(summarize, "_throttle_provider", AsyncMock()),
        patch.object(summarize, "_SUMMARY_CACHE", {}),
        patch.object(summarize, "_provider_cooldowns", {}),
        patch.object(summarize, "_model_cooldowns", {}),
        patch.object(summarize, "_key_cooldowns", {}),
        patch.object(summarize, "_key_model_cooldowns", {}),
        patch.object(summarize, "_key_global_cooldowns", {}),
        patch.object(summarize.agentrouter_pool, "get_all_active_tokens", return_value=["fake-ar-key"]),
        patch.object(summarize.google_pool, "get_all_active_tokens", return_value=[]),
        patch.object(summarize.groq_pool, "get_all_active_tokens", return_value=[]),
    ):
        await summarize._summarize_inner(
            prompt='Верни JSON {"reply": "ok"}',
            text_dump="ping",
            model_preference="default",
            output_format="html",
        )

    assert captured_sys
    assert "Current calendar year is" not in captured_sys[0]


# =============================================================================
# 6. Admin receives /shit and /dopros with zero immunity leak
# =============================================================================

@pytest.mark.asyncio
async def test_admin_target_receives_shit_and_dopros_without_leak(isolated_test_db):
    import json
    import time as real_time

    db = isolated_test_db
    attacker_id = 880101
    admin_target_id = 880102
    board_id = "b"
    main._SHIT_CD.clear() if hasattr(main, "_SHIT_CD") else None
    main.USER_DOPROS_COOLDOWN.clear()
    main.ACTIVE_DOPROS.clear()

    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, ?, 5000, 50, ?) "
        "ON CONFLICT(user_id, board_id) DO UPDATE SET posts_count=50, active_items=excluded.active_items",
        (attacker_id, board_id, json.dumps({"shit_gun": True, "shit_charges": 3})),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, ?, 5000, 50, ?) "
        "ON CONFLICT(user_id, board_id) DO UPDATE SET posts_count=50, active_items=excluded.active_items",
        (admin_target_id, board_id, json.dumps({})),
    )
    await db.commit()

    def _make_reply_msg(uid: int, text: str):
        m = MagicMock()
        m.from_user = MagicMock(id=uid, is_bot=False)
        m.chat = MagicMock(id=-100555666, type="supergroup")
        m.text = text
        m.caption = None
        m.reply_to_message = MagicMock(message_id=777, from_user=MagicMock(id=admin_target_id, is_bot=False))
        m.bot = MagicMock()
        m.bot.send_message = AsyncMock()
        m.answer = AsyncMock()
        m.reply = AsyncMock()
        m.delete = AsyncMock()
        return m

    shit_msg = _make_reply_msg(attacker_id, "/shit")
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=admin_target_id)),
        patch.object(main, "is_admin", side_effect=lambda uid, _b=None: uid == admin_target_id),
        patch.object(main, "check_isolation_combat_guard", AsyncMock(return_value=False)),
        patch.object(main, "handle_attack_abuse_check", AsyncMock(return_value=False)),
        patch.object(main, "log_global_event", AsyncMock()),
        patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=False)),
    ):
        await main.cmd_shit(shit_msg, board_id=board_id)

    cur = await db.execute(
        "SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?",
        (admin_target_id, board_id),
    )
    row = await cur.fetchone()
    admin_items = json.loads(row[0] or "{}")
    assert admin_items.get("shit_until", 0) > real_time.time()
    all_shit_out = " ".join(str(c.args[0]) for c in shit_msg.answer.call_args_list + shit_msg.reply.call_args_list if c.args)
    assert "ПРОМАХ!" not in all_shit_out and "Администратор" not in all_shit_out

    dopros_msg = _make_reply_msg(attacker_id, "/dopros")
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=admin_target_id)),
        patch.object(main, "is_admin", side_effect=lambda uid, _b=None: uid == admin_target_id),
        patch.object(main, "check_isolation_combat_guard", AsyncMock(return_value=False)),
    ):
        await main.cmd_dopros(dopros_msg, board_id=board_id)

    assert dopros_msg.bot.send_message.await_count >= 1
    dop_html = dopros_msg.bot.send_message.call_args_list[0].kwargs["text"]
    assert "ПОВЕСТКА НА ДОПРОС В ОТДЕЛ «К»" in dop_html
    assert "погоны" not in dop_html and "Администратор" not in dop_html
    main.ACTIVE_DOPROS.clear()


# =============================================================================
# 7. /whisper shadow-mute silent drop, ignore_case/ignore_mention, UTF-16 caption
# =============================================================================

@pytest.mark.asyncio
async def test_whisper_shadow_muted_silent_ack_and_utf16_caption_split():
    main._WHISPER_DEDUP_CACHE.clear()
    main._WHISPER_RATE_CACHE.clear()

    # Check decorator flags ignore_case=True, ignore_mention=True
    whisper_cmd_filter = None
    for h in main.dp.message.handlers:
        if getattr(h.callback, "__name__", "") == "cmd_whisper":
            for f in h.filters:
                if isinstance(f.callback, Command):
                    whisper_cmd_filter = f.callback
                    break
    assert whisper_cmd_filter is not None
    assert whisper_cmd_filter.ignore_case is True
    assert whisper_cmd_filter.ignore_mention is True

    # Shadow-muted sender gets fake ack without delivery to target or admin
    replied = MagicMock(chat=MagicMock(id=1001), message_id=88, text="Пост #4242", caption=None)
    msg = MagicMock()
    msg.from_user = MagicMock(id=990011, is_bot=False)
    msg.chat = MagicMock(id=-100100, type="supergroup")
    msg.text = "/whisper Секрет"
    msg.caption = None
    msg.photo = None
    msg.reply_to_message = replied
    msg.bot = MagicMock()
    msg.bot.send_message = AsyncMock()
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()
    for kind in ("video", "animation", "voice", "audio", "document", "sticker", "video_note"):
        setattr(msg, kind, None)

    with (
        patch.object(main, "get_pool", AsyncMock(return_value=MagicMock())),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=990022)),
        patch.object(main, "BOARD_CONFIG", {"b": {"admins": {999999}}}),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=True)),
    ):
        await main.cmd_whisper(msg, board_id="b")

    msg.bot.send_message.assert_not_awaited()
    msg.answer.assert_awaited_once_with("✅ Шёпот отправлен!")
    assert not main._WHISPER_DEDUP_CACHE
    assert not main._WHISPER_RATE_CACHE

    # Emoji-heavy header > 1024 UTF-16 code units (even if len() < 1024) splits caption cleanly
    fake_bot = MagicMock()
    fake_bot.send_photo = AsyncMock()
    fake_bot.send_message = AsyncMock()
    emoji_header = "🔥" * 600  # len() == 600, UTF-16 code units == 1200 > 1024
    await main._send_whisper_payload(fake_bot, 12345, emoji_header, "photo", "fid_123")
    assert fake_bot.send_photo.call_args.kwargs["caption"] is None
    fake_bot.send_message.assert_awaited_once_with(12345, emoji_header, parse_mode="HTML")
