# -*- coding: utf-8 -*-
"""Wave 17 Track 4 regression tests for main.py UX/gates and abu_engine single-pass mutation."""
from __future__ import annotations

import asyncio
import json
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import abu_engine
import common.config as common_config
import main


def _make_msg(user_id: int, text: str = "", *, chat_id: int | None = None, chat_type: str = "private") -> MagicMock:
    m = MagicMock()
    m.from_user = SimpleNamespace(id=user_id, is_bot=False, username="tester", first_name="Test")
    m.chat = SimpleNamespace(id=chat_id if chat_id is not None else user_id, type=chat_type)
    m.message_id = 5001
    m.text = text
    m.caption = None
    sent = SimpleNamespace(message_id=5002, chat=SimpleNamespace(id=m.chat.id, type=chat_type))
    m.answer = AsyncMock(return_value=sent)
    m.reply = AsyncMock(return_value=sent)
    m.delete = AsyncMock()
    m.bot = MagicMock()
    m.bot.id = 999999
    m.bot.get_me = AsyncMock(return_value=SimpleNamespace(username="dvach_test_bot"))
    m.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=5003))
    m.reply_to_message = None
    return m


# =============================================================================
# 1. _is_site_online() gates on reply DM and admin report card
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("site_online", [False, True])
async def test_reply_notifier_gates_web_button_on_site_online(site_online: bool):
    recipient_id = 71001
    src_num = 100
    rep_num = 101
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=9001))

    note = {
        "recipient_id": recipient_id,
        "source_post_num": src_num,
        "reply_post_num": rep_num,
        "board_id": "b",
    }
    posts = {
        src_num: {"board_id": "b", "thread_id": src_num, "author_id": recipient_id, "content": {"type": "text", "text": "op"}},
        rep_num: {"board_id": "b", "thread_id": src_num, "author_id": 71002, "content": {"type": "text", "text": "reply text"}},
    }

    async def _fast_sleep(sec):
        if sec >= 20:
            return
        raise asyncio.CancelledError()

    with (
        patch.object(main, "ENABLE_REPLY_NOTIFICATIONS", True),
        patch.object(main, "get_and_clear_notification_queue", AsyncMock(side_effect=[[note], asyncio.CancelledError()])),
        patch.object(main, "messages_storage", posts),
        patch.object(main, "GLOBAL_BOTS", {"b": fake_bot}),
        patch.object(main, "BOARD_CONFIG", {"b": {"username": "dvach_test_bot"}}),
        patch.object(main, "THREAD_BOARDS", set()),
        patch.object(main, "board_data", {"b": {"user_settings": {}, "users": {"active": {recipient_id}, "banned": set()}}}),
        patch.object(common_config, "SITE_ONLINE", site_online),
        patch("asyncio.sleep", side_effect=_fast_sleep),
    ):
        await main.reply_notifier_task()

    fake_bot.send_message.assert_awaited_once()
    kb = fake_bot.send_message.call_args.kwargs["reply_markup"]
    if site_online:
        assert kb is not None
        urls = [btn.url for row in kb.inline_keyboard for btn in row if btn.url]
        assert any("tgach.top" in u for u in urls)
    else:
        assert kb is None


@pytest.mark.asyncio
@pytest.mark.parametrize("site_online", [False, True])
async def test_process_report_pipeline_gates_tgach_link_on_site_online(site_online: bool):
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=777))
    msg = _make_msg(72001, "/report spam")
    fake_post = {
        "board_id": "b",
        "thread_id": 640000,
        "author_id": 72002,
        "text_content": "bad post",
        "content": {"type": "text", "text": "bad post"},
    }

    with (
        patch.object(main, "get_post_by_num", AsyncMock(return_value=fake_post)),
        patch.object(main, "fetch_user_report_dossier", AsyncMock(return_value=("dossier", 10, 2))),
        patch.object(main, "analyze_report_with_ai", AsyncMock(return_value={"full_analysis": "Вердикт для анона: ок"})),
        patch.object(main, "delete_message_after_delay", AsyncMock()),
        patch.object(main, "ADMIN_IDS", [72999]),
        patch.object(main, "BOARD_CONFIG", {"b": {"admins": set()}}),
        patch.object(main, "_is_admin_dm_deactivated", return_value=False),
        patch.object(common_config, "SITE_ONLINE", site_online),
    ):
        await main.process_report_pipeline(
            bot=bot,
            message=msg,
            reported_msg=None,
            author_id=72002,
            board_id="b",
            post_num=640123,
            reason_text="spam",
        )

    bot.send_message.assert_awaited_once()
    admin_text = bot.send_message.call_args.args[1]
    if site_online:
        assert "https://tgach.top/b/res/640000.html#post-640123" in admin_text
    else:
        assert "tgach.top" not in admin_text
        assert "<code>#640123</code>" in admin_text


# =============================================================================
# 2. witching_hour_ghost_worker receives full bots dict
# =============================================================================


@pytest.mark.asyncio
async def test_start_background_tasks_passes_full_bots_dict_to_witching_hour():
    import witching_hour

    bot_b = MagicMock()
    bot_sex = MagicMock()
    bots_dict = {"b": bot_b, "sex": bot_sex}
    captured: list = []

    async def _fake_worker(arg):
        captured.append(arg)

    async def _noop(*_args, **_kwargs):
        return None

    factories: dict[str, object] = {}

    def _fake_spawn(coro):
        if asyncio.iscoroutine(coro):
            coro.close()
        return MagicMock(done=lambda: True)

    def _capture_runner(factory, name):
        factories[name] = factory
        return _noop()

    with (
        patch.object(main, "_WITCHING_HOUR_TASKS", {}),
        patch.object(main, "ENABLE_REPLY_NOTIFICATIONS", False),
        patch.object(main, "start_event_loop_stall_watchdog", MagicMock()),
        patch("common.bot_pool.global_bot_pool", None),
        patch.object(main, "spawn_task", side_effect=_fake_spawn),
        patch.object(main, "_run_background_task", new=_capture_runner),
        patch.object(witching_hour, "witching_hour_ghost_worker", side_effect=_fake_worker),
        patch.object(witching_hour, "witching_hour_scheduler", side_effect=_noop),
    ):
        await main.start_background_tasks(bots_dict, None)
        assert "witching_hour_ghost_worker" in factories
        await factories["witching_hour_ghost_worker"]()

    assert len(captured) == 1
    assert captured[0] is bots_dict


# =============================================================================
# 3. New wallet starting balance 50..100 ₪ (existing users untouched)
# =============================================================================


@pytest.mark.asyncio
async def test_cmd_wallet_new_user_starts_with_50_to_100(isolated_test_db):
    db = isolated_test_db
    uid = 73001
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")
    await db.commit()

    msg = _make_msg(uid, "/wallet")
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "db_lock", main.LazyLock() if hasattr(main, "LazyLock") else AsyncMock()),
    ):
        await main.cmd_wallet(msg, board_id="b", stream="ru")

    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)) as cur:
        row = await cur.fetchone()
    assert row is not None
    assert 50.0 <= float(row[0]) <= 100.0

    # Existing user with verified=1 and balance=0 stays at 0 (no backfill)
    uid_old = 73002
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, is_verified_b, last_failed_amount) VALUES (?, 'b', 0, 1, 0)",
        (uid_old,),
    )
    await db.commit()
    msg_old = _make_msg(uid_old, "/wallet")
    with patch.object(main, "get_pool", AsyncMock(return_value=db)):
        await main.cmd_wallet(msg_old, board_id="b", stream="ru")
    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (uid_old,)) as cur:
        row_old = await cur.fetchone()
    assert float(row_old[0]) == 0.0


# =============================================================================
# 4. 1-tap P2P Market discovery (shop hub badge, dressing room, lootbox reveal)
# =============================================================================


@pytest.mark.asyncio
async def test_fetch_active_market_count_and_shop_hub_badge(isolated_test_db):
    db = isolated_test_db
    # Missing table -> graceful 0
    await db.execute("DROP TABLE IF EXISTS MarketListings")
    await db.commit()
    assert await main._fetch_active_market_count(db) == 0

    await db.execute(
        "CREATE TABLE MarketListings (id INTEGER PRIMARY KEY AUTOINCREMENT, status TEXT NOT NULL)"
    )
    await db.executemany(
        "INSERT INTO MarketListings (status) VALUES (?)",
        [("active",), ("active",), ("active",), ("sold",), ("cancelled",)],
    )
    await db.commit()
    assert await main._fetch_active_market_count(db) == 3

    _, kb0 = main._build_main_shop_hub(123, 500.0, market_count=0)
    btns0 = [btn.text for row in kb0.inline_keyboard for btn in row]
    assert "🏪 P2P Барахолка (/market)" in btns0

    _, kb3 = main._build_main_shop_hub(123, 500.0, market_count=3)
    btns3 = [btn.text for row in kb3.inline_keyboard for btn in row]
    assert "🏪 P2P Барахолка (3 лотов)" in btns3


def test_dressing_room_sell_button_only_for_unequipped_unbroken():
    items = {
        "owned_hat_crown": True,
        "hat_crown_is_permanent": True,
        "equipped_head": "hat_crown",
        "owned_hat_cat_ears": True,
        "hat_cat_ears_is_permanent": True,
        "owned_hat_tophat": True,
        "hat_tophat_is_permanent": True,
        "hat_tophat_durability": 0.0,
        "hat_tophat_broken": True,
    }
    _, kb = main._build_dressing_room_content(12345, 5000.0, items, page=1, page_size=6)
    sell_cbs = [
        btn.callback_data
        for row in kb.inline_keyboard
        for btn in row
        if btn.callback_data and btn.callback_data.startswith("market_sell_item:")
    ]
    assert sell_cbs == ["market_sell_item:hat_cat_ears"]


def test_lootbox_opened_content_sell_button_behavior():
    # Freshly dropped sellable weapon
    owned_knife = {"knife_gun": True}
    reveal_knife = (
        "📦 <b>МУСОРНЫЙ ПАКЕТ РАСПАКОВАН!</b>\n\n"
        "🏅 <b>Тир:</b> Редкий\n"
        "🎁 <b>Награда:</b> <b>🔪 Заточка</b>\n"
        "📝 <i>Острый артефакт.</i>"
    )
    _, kb1 = main._build_lootbox_opened_content(reveal_knife, 123, 500.0, owned_knife)
    cbs1 = [b.callback_data for r in kb1.inline_keyboard for b in r]
    assert "market_sell_item:knife" in cbs1

    # Duplicate/compensation drop must NOT show sell button
    reveal_dup = reveal_knife + "\n\nДубликат — компенсация 30 ₪!"
    _, kb2 = main._build_lootbox_opened_content(reveal_dup, 123, 500.0, owned_knife)
    cbs2 = [b.callback_data for r in kb2.inline_keyboard for b in r]
    assert not any(c.startswith("market_sell_item:") for c in cbs2)

    # Recycle cashback ("кэшбэк" / "утиль") must NOT show sell button either
    reveal_cb = reveal_knife + "\n\n♻️ Начислен кэшбэк (утиль +45 ₪)!"
    _, kb2b = main._build_lootbox_opened_content(reveal_cb, 123, 500.0, owned_knife)
    cbs2b = [b.callback_data for r in kb2b.inline_keyboard for b in r]
    assert not any(c.startswith("market_sell_item:") for c in cbs2b)

    # Cash-only drop must NOT show sell button
    reveal_cash = (
        "📦 <b>МУСОРНЫЙ ПАКЕТ РАСПАКОВАН!</b>\n\n"
        "🎁 <b>Награда:</b> <b>🪙 Мелочь (15 ₪)</b>\n"
    )
    _, kb3 = main._build_lootbox_opened_content(reveal_cash, 123, 500.0, owned_knife)
    cbs3 = [b.callback_data for r in kb3.inline_keyboard for b in r]
    assert not any(c.startswith("market_sell_item:") for c in cbs3)

    # Explicit sellable_item_id override
    _, kb4 = main._build_lootbox_opened_content(reveal_cash, 123, 500.0, {}, sellable_item_id="hat_crown")
    cbs4 = [b.callback_data for r in kb4.inline_keyboard for b in r]
    assert "market_sell_item:hat_crown" in cbs4


# =============================================================================
# 5. cmd_amulet shows free /slop hide + quick buy button with owner recorded
# =============================================================================


@pytest.mark.asyncio
async def test_cmd_amulet_without_amulet_offers_slop_hide_and_quick_buy(isolated_test_db):
    db = isolated_test_db
    uid = 74001
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 5000.0, '{}')",
        (uid,),
    )
    await db.commit()

    msg = _make_msg(uid, "/amulet")
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "db_lock", MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock())),
        patch.object(main, "_MENU_MESSAGE_OWNERS", {}),
    ):
        await main.cmd_amulet(msg, board_id="b", stream="ru")
        msg.reply.assert_awaited_once()
        text = msg.reply.call_args.args[0]
        kb = msg.reply.call_args.kwargs["reply_markup"]
        assert "/slop hide" in text
        cbs = [b.callback_data for r in kb.inline_keyboard for b in r]
        assert "shop_buy_cyberchad_amulet" in cbs
        fake_cb = SimpleNamespace(
            from_user=SimpleNamespace(id=uid),
            message=SimpleNamespace(chat=SimpleNamespace(id=msg.chat.id), message_id=5002),
        )
        assert main._check_menu_owner(fake_cb) is True


# =============================================================================
# 6. abu_engine._mutate_text single-pass prevents double mutation
# =============================================================================


def test_abu_mutate_text_single_pass_no_double_mutation():
    colliding = [
        ("родители", "батя в майке-алкоголичке"),
        ("родители", "батя с подтяжками"),
        ("родители", "батя с похмелья"),
        ("зарплата", "балтики 9"),
        ("зарплата", "охоты крепкой"),
        ("магазин", "Пятерочка у в сычевальне"),
        ("почему", "ради какого хуя"),
        ("отец", "батя в майке-алкоголичке в майке-алкоголичке"),
        ("мама", "раздатчица борща"),
        ("купила", "спустила дошираки"),
        ("хочет", "жаждет легких шекелей"),
        ("погиб", "сгорел на заводском цеху"),
        ("враг", "сосед с перфоратором Makita с перфоратором"),
        ("пока", "пополз в сычевальню спать"),
    ]
    random.seed(42)
    with patch.object(random, "random", return_value=0.99):
        for src_word, forbidden_nested in colliding:
            for _ in range(40):
                out = abu_engine._mutate_text(src_word)
                assert forbidden_nested not in out, (
                    f"Double mutation detected: {src_word!r} -> {out!r} (matched {forbidden_nested!r})"
                )
