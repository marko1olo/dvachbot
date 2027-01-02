# -*- coding: utf-8 -*-
"""Wave 25 targeted tests: trailing-slash routing, referrals, /pay isolation & CTAs,
/shop extinguisher vs aminazin clarity, /dossier & /passport cohesion, and help_text.py parity.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.types import Chat, Message, User

import help_text
import main
from common.anon_identity import get_anon_id, get_referral_code
from common.referral_engine import (
    REFERRAL_REWARD_REFEREE,
    REFERRAL_REWARD_REFERRER,
)


def _make_dummy_lock():
    class _DummyLock:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def is_owned_by_current_task(self):
            return True

    return _DummyLock()


def _make_user_msg(user_id: int, text: str, *, with_reply: bool = False) -> MagicMock:
    m = MagicMock()
    m.from_user = SimpleNamespace(
        id=user_id,
        is_bot=False,
        username="anon_tester",
        first_name="Anon",
        language_code="ru",
    )
    m.chat = SimpleNamespace(id=user_id, type="private")
    m.message_id = 4201
    m.text = text
    m.caption = None
    m.answer = AsyncMock(return_value=SimpleNamespace(message_id=9001, chat=SimpleNamespace(id=user_id)))
    m.reply = AsyncMock(return_value=SimpleNamespace(message_id=9002, chat=SimpleNamespace(id=user_id)))
    m.delete = AsyncMock()
    m.bot = MagicMock()
    m.bot.id = 888888
    m.bot.get_me = AsyncMock(return_value=SimpleNamespace(id=888888, username="dvach_chatbot"))
    m.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=9003))
    if with_reply:
        m.reply_to_message = MagicMock()
        m.reply_to_message.chat = SimpleNamespace(id=user_id)
        m.reply_to_message.message_id = 3100
        m.reply_to_message.from_user = SimpleNamespace(id=888888, is_bot=True)
    else:
        m.reply_to_message = None
    return m


async def _find_matched_handler_name(text: str) -> str | None:
    user = User(id=777001, is_bot=False, first_name="Anon", username="tester")
    chat = Chat(id=777001, type="private")
    mock_bot = MagicMock()
    mock_bot.id = 888888
    mock_bot.me = AsyncMock(return_value=User(id=888888, is_bot=True, first_name="Dvach", username="dvach_chatbot"))
    msg = Message.model_construct(
        message_id=101,
        date=datetime.now(),
        chat=chat,
        from_user=user,
        text=text,
    )
    for handler in main.dp.message.handlers:
        res, _ = await handler.check(msg, bot=mock_bot, event_from_user=user, event_chat=chat)
        if res:
            return getattr(handler.callback, "__name__", None)
    for router in main.dp.sub_routers:
        for handler in router.message.handlers:
            res, _ = await handler.check(msg, bot=mock_bot, event_from_user=user, event_chat=chat)
            if res:
                return getattr(handler.callback, "__name__", None)
    return None


@pytest.mark.parametrize(
    "text,expected_matches,expected_caption",
    [
        ("/yuri/", [("yuri", "", "")], ""),
        ("/fap/", [("fap", "", "")], ""),
        ("/yuri10/", [("yuri", "10", "")], ""),
        ("/yuri/ 5", [("yuri", "", "5")], ""),
        ("/yuri/ nice art", [("yuri", "", "")], "nice art"),
        ("/yuri/ /neko/", [("yuri", "", ""), ("neko", "", "")], ""),
        ("/yuri@dvach_chatbot/", [("yuri", "", "")], ""),
        ("/fap5/", [("fap", "5", "")], ""),
        ("/neko 3 /yuri/ вечер", [("neko", "", "3"), ("yuri", "", "")], "вечер"),
        ("foo/yuri/bar", [], "foo/yuri/bar"),
        ("/yuri/bar", [], "/yuri/bar"),
        ("/yuri//", [], "/yuri//"),
        ("https://example.com/yuri/", [], "https://example.com/yuri/"),
        ("/yuribar", [], "/yuribar"),
    ],
)
def test_trailing_slash_anime_regex_precision(text, expected_matches, expected_caption):
    matches = main.RE_ANIME_STACK.findall(text)
    assert [(c.lower(), n1, n2) for c, n1, n2 in matches] == expected_matches
    assert main.RE_ANIME_STACK.sub("", text).strip() == expected_caption
    if expected_matches and text.startswith("/"):
        assert main.RE_ANIME_CMD.match(text) is not None
    elif not text.startswith("/"):
        assert main.RE_ANIME_CMD.match(text) is None
    else:
        assert main.RE_ANIME_CMD.match(text) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,expected_handler",
    [
        ("/yuri/", "handle_stacked_anime_commands"),
        ("/fap/", "handle_stacked_anime_commands"),
        ("/yuri10/", "handle_stacked_anime_commands"),
        ("/yuri/ 5", "handle_stacked_anime_commands"),
        ("/nsfw/", "handle_stacked_anime_commands"),
        ("/nsfw on", "cmd_nsfw"),
        ("/sex/", "cmd_show_board_info"),
        ("/b/", "cmd_show_board_info"),
        ("/yuri/bar", "handle_unknown_command_spam"),
        ("/yuri//", "handle_unknown_command_spam"),
    ],
)
async def test_trailing_slash_dispatcher_bypasses_fallback(text, expected_handler):
    matched = await _find_matched_handler_name(text)
    assert matched == expected_handler, f"{text!r} routed to {matched!r}, expected {expected_handler!r}"


@pytest.mark.asyncio
async def test_cmd_show_board_info_accepts_trailing_slash():
    msg = _make_user_msg(777010, "/sex/")
    await main.cmd_show_board_info(msg, board_id="b", stream="ru")
    msg.answer.assert_awaited_once()
    sent_text = msg.answer.await_args.args[0]
    assert "/sex/" in sent_text
    assert "dvach_sex_chatbot" in sent_text


@pytest.mark.asyncio
@pytest.mark.parametrize("payload_prefix", ["ref_", ""])
async def test_start_referral_attribution_end_to_end(isolated_test_db, payload_prefix):
    db = isolated_test_db
    referrer_id = 8801001 if payload_prefix else 8801003
    referee_id = 8801002 if payload_prefix else 8801004
    ref_code = get_referral_code(referrer_id)

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, referrals_count, status) "
        "VALUES (?, 'b', 500.0, 10, 0, 'active')",
        (referrer_id,),
    )
    await db.execute(
        "INSERT OR REPLACE INTO ReferralAliases (code, user_id) VALUES (?, ?)",
        (ref_code, referrer_id),
    )
    await db.commit()

    b_data = main.board_data["b"]
    prev_active = set(b_data.setdefault("users", {"active": set(), "banned": set()})["active"])
    b_data["users"]["active"].discard(referee_id)

    msg = _make_user_msg(referee_id, f"/start {payload_prefix}{ref_code}")
    state = MagicMock(spec=FSMContext)
    lock = _make_dummy_lock()

    try:
        with (
            patch.object(main, "get_pool", AsyncMock(return_value=db)),
            patch("common.referral_engine.db_lock", lock),
            patch("common.db_pool.db_lock", lock),
            patch("common.db_pool.get_pool", AsyncMock(return_value=db)),
            patch.object(main, "add_or_activate_user", AsyncMock()),
            patch.object(main, "_lazy_load_user_settings", AsyncMock()),
            patch.object(main, "send_welcome_sequence", AsyncMock(return_value=True)),
            patch.object(main, "send_active_pin_to_new_user", AsyncMock()),
            patch.object(main, "spawn_task", side_effect=lambda coro, **kw: coro.close()),
        ):
            await main.cmd_start(msg, state=state, board_id="b", stream="ru")
    finally:
        b_data["users"]["active"] = prev_active

    async with db.execute(
        "SELECT referrer_id, referred_id, reward_amount, status FROM Referrals WHERE referred_id = ?",
        (referee_id,),
    ) as cur:
        ref_row = await cur.fetchone()
    assert ref_row == (referrer_id, referee_id, REFERRAL_REWARD_REFERRER, "active")

    async with db.execute(
        "SELECT balance, referrals_count FROM Users WHERE user_id = ? AND board_id = 'b'",
        (referrer_id,),
    ) as cur:
        r_bal, r_cnt = await cur.fetchone()
    assert r_bal == pytest.approx(500.0 + REFERRAL_REWARD_REFERRER)
    assert r_cnt == 1

    async with db.execute(
        "SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'",
        (referee_id,),
    ) as cur:
        (new_bal,) = await cur.fetchone()
    assert new_bal == pytest.approx(REFERRAL_REWARD_REFEREE)

    async with db.execute(
        "SELECT category, amount FROM UserTransactions WHERE user_id IN (?, ?) ORDER BY id",
        (referrer_id, referee_id),
    ) as cur:
        txs = await cur.fetchall()
    assert ("referral", REFERRAL_REWARD_REFERRER) in txs
    assert ("referral_welcome", REFERRAL_REWARD_REFEREE) in txs


@pytest.mark.asyncio
async def test_start_reserved_payload_does_not_trigger_referral(isolated_test_db):
    db = isolated_test_db
    uid = 8801099
    msg = _make_user_msg(uid, "/start help")
    state = MagicMock(spec=FSMContext)
    b_data = main.board_data["b"]
    prev_active = set(b_data["users"]["active"])
    b_data["users"]["active"].add(uid)
    try:
        with (
            patch("common.referral_engine.process_start_referral", AsyncMock()) as mock_ref,
            patch("banner_manager.send_banner_message", AsyncMock(return_value=SimpleNamespace(message_id=1))),
        ):
            await main.cmd_start(msg, state=state, board_id="b", stream="ru")
            mock_ref.assert_not_awaited()
    finally:
        b_data["users"]["active"] = prev_active


@pytest.mark.asyncio
async def test_quick_menu_invite_includes_referral_link_and_share_button(isolated_test_db):
    db = isolated_test_db
    uid = 8802001
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=uid)
    cb.message = MagicMock()
    cb.message.answer = AsyncMock()
    expected_code = get_referral_code(uid)
    with patch.object(main, "get_pool", AsyncMock(return_value=db)), \
         patch("common.referral_engine.db_lock", _make_dummy_lock()):
        await main._handle_quick_menu_invite(cb, "b", "ru")

    cb.message.answer.assert_awaited_once()
    text = cb.message.answer.await_args.args[0]
    kb = cb.message.answer.await_args.kwargs["reply_markup"]
    assert f"?start=ref_{expected_code}" in text
    assert f"{int(REFERRAL_REWARD_REFERRER):,}" in text
    assert kb.inline_keyboard[0][0].url.startswith("https://t.me/share/url?")


@pytest.mark.asyncio
async def test_wallet_and_rates_show_current_referral_reward(isolated_test_db):
    db = isolated_test_db
    rates_text, _ = main._get_tgach_rates_content()
    assert "+1488" not in rates_text
    assert f"+{int(REFERRAL_REWARD_REFERRER):,}" in rates_text

    uid = 8802005
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, status) VALUES (?, 'b', 1000.0, 5, 'active')",
        (uid,),
    )
    await db.commit()
    msg = _make_user_msg(uid, "/wallet")
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch("banner_manager.send_banner_message", AsyncMock(return_value=SimpleNamespace(message_id=1))) as mock_banner,
    ):
        await main.cmd_wallet(msg, board_id="b", stream="ru")
    kb = mock_banner.await_args.kwargs["reply_markup"]
    flat_texts = [b.text for row in kb.inline_keyboard for b in row]
    assert any(f"{int(REFERRAL_REWARD_REFERRER):,}" in t for t in flat_texts)
    assert all("1488" not in t for t in flat_texts)
    wallet_caption = mock_banner.await_args.kwargs["caption"]
    assert "Доступно к выводу" not in wallet_caption
    assert "Доступно для трат, ставок и /bank" in wallet_caption
    assert any("шутка" in t for t in flat_texts)


@pytest.mark.asyncio
async def test_start_withdrawal_is_transparent_prank(isolated_test_db):
    db = isolated_test_db
    uid = 8802006
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, status) VALUES (?, 'b', 500.0, 5, 'active')",
        (uid,),
    )
    await db.commit()
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=uid)
    cb.answer = AsyncMock()
    state = MagicMock(spec=FSMContext)
    state.set_state = AsyncMock()
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "_render_shop_subview", AsyncMock()) as mock_render,
    ):
        await main.cb_start_withdrawal(cb, state=state, board_id="b")
    wd_text = mock_render.await_args.args[1]
    assert "шуточный симулятор" in wd_text
    assert "не выводятся" in wd_text


@pytest.mark.asyncio
async def test_work_card_uses_ssot_crosslinks_and_fits_caption(isolated_test_db):
    db = isolated_test_db
    uid = 8802007
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, status, active_items) "
        "VALUES (?, 'b', 1500.0, 12, 'active', '{\"lootbox_trash\": 1}')",
        (uid,),
    )
    await db.commit()
    with patch.object(main, "get_pool", AsyncMock(return_value=db)):
        caption, kb = await main._build_work_card(uid, "b")
    assert len(caption) <= 1024
    cbs = {b.callback_data for row in kb.inline_keyboard for b in row}
    assert {"market_main_hub", "auc_page:1", "bet:hub", "court:info", "bank_main_hub", "shop_cat_lootbox"}.issubset(cbs)


@pytest.mark.asyncio
async def test_pay_blocks_isolated_users_and_sends_cta_dm(isolated_test_db):
    db = isolated_test_db
    sender, target, iso_user = 8803001, 8803002, 8803003
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")
    for uid, bal, iso in ((sender, 5000.0, 0), (target, 1000.0, 0), (iso_user, 5000.0, 1)):
        await db.execute(
            "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, is_isolated, status, active_items) "
            "VALUES (?, 'b', ?, 20, ?, 'active', '{}')",
            (uid, bal, iso),
        )
    await db.commit()
    iso_tag = get_anon_id(iso_user)
    lock = _make_dummy_lock()

    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch("common.db_pool.db_lock", lock),
        patch.object(main, "db_lock", lock),
        patch.object(main, "add_to_abu_fund", AsyncMock()),
    ):
        # 1. Isolated sender blocked without leaking anon tag
        msg_iso_s = _make_user_msg(iso_user, f"/pay {target} 100")
        await main.cmd_pay(msg_iso_s, board_id="b", stream="ru")
        msg_iso_s.answer.assert_awaited_once()
        assert iso_tag not in msg_iso_s.answer.await_args.args[0]
        msg_iso_s.bot.send_message.assert_not_awaited()

        # 2. Isolated target blocked without leaking anon tag
        msg_iso_t = _make_user_msg(sender, f"/pay {iso_user} 100")
        await main.cmd_pay(msg_iso_t, board_id="b", stream="ru")
        msg_iso_t.reply.assert_awaited_once()
        assert iso_tag not in msg_iso_t.reply.await_args.args[0]
        msg_iso_t.bot.send_message.assert_not_awaited()

        # 3. Normal transfer sends DM card with live CTA buttons
        msg_ok = _make_user_msg(sender, f"/pay {target} 100")
        await main.cmd_pay(msg_ok, board_id="b", stream="ru")
        msg_ok.bot.send_message.assert_awaited_once()
        dm_args = msg_ok.bot.send_message.await_args
        assert dm_args.args[0] == target
        assert "ТЕБЕ ПРИВАЛИЛИ ШЕКЕЛИ" in dm_args.args[1]
        dm_cbs = [b.callback_data for row in dm_args.kwargs["reply_markup"].inline_keyboard for b in row]
        assert set(dm_cbs) == {"cas:hub", "shop_main_hub", "bank_main", "prof_wallet"}


def test_shop_clarifies_extinguisher_obep_vs_aminazin():
    weapons_text, _ = main._build_weapons_shop_content(8804001, 5000.0)
    assert "3 заряда" in weapons_text
    assert "/raid_oligarch" in weapons_text
    assert "Аминазин" in weapons_text

    pharma_text, _ = main._build_pharma_shop_content(8804001, 5000.0)
    assert "только для себя" in pharma_text
    assert "Огнетушитель" in pharma_text


@pytest.mark.asyncio
async def test_dossier_has_crosslink_buttons_and_owner_lock(isolated_test_db):
    db = isolated_test_db
    uid = 8805001
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, status, active_items) "
        "VALUES (?, 'b', 5000.0, 25, 'active', '{}')",
        (uid,),
    )
    await db.commit()

    msg = _make_user_msg(uid, "/dossier")
    fake_stats = {
        "posts_count": 25,
        "balance": 5000,
        "cringe_pct": 10.0,
        "mutes": 0,
        "rx_received": 12,
        "role_str": "Анон",
        "rank": 1,
        "total_users": 10,
        "approval_pct": 90,
    }
    sent_obj = SimpleNamespace(message_id=556677, chat=SimpleNamespace(id=uid))
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "db_lock", _make_dummy_lock()),
        patch.object(main, "add_to_abu_fund", AsyncMock()),
        patch.object(main, "spawn_task", side_effect=lambda coro, **kw: coro.close()),
        patch("stats_generator.fetch_user_stats_data", return_value=fake_stats),
        patch("stats_generator.generate_schizo_name", return_value="Тестовый Анон"),
        patch("banner_manager.send_banner_message", AsyncMock(return_value=sent_obj)) as mock_banner,
    ):
        await main.cmd_dossier(msg, board_id="b", stream="ru")

    kb = mock_banner.await_args.kwargs["reply_markup"]
    cbs = {b.callback_data for row in kb.inline_keyboard for b in row}
    assert {"prof_card", "prof_wallet", "shop_main_hub", "market_main_hub", "work_main_hub", "darknet_hub"} == cbs
    assert main._MENU_MESSAGE_OWNERS.get((uid, 556677)) == uid
    caption = mock_banner.await_args.kwargs["caption"]
    for cmd in ("/auction", "/bet", "/court", "/battle", "/darknet"):
        assert cmd in caption


@pytest.mark.asyncio
async def test_passport_crosslinks_into_live_loops(isolated_test_db):
    db = isolated_test_db
    uid = 8805002
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, status, active_items) "
        "VALUES (?, 'b', 5000.0, 25, 'active', '{}')",
        (uid,),
    )
    await db.commit()
    msg = _make_user_msg(uid, "/passport")
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "spawn_task", side_effect=lambda coro, **kw: coro.close()),
        patch("stats_generator.generate_user_stats_card", return_value=(None, "Паспорт анона")),
    ):
        await main.cmd_passport(msg, board_id="b", stream="ru")

    kb = msg.answer.await_args.kwargs["reply_markup"]
    cbs = {b.callback_data for row in kb.inline_keyboard for b in row}
    assert {"prof_ref", "shop_main_hub", "market_main_hub", "work_main_hub", "darknet_hub", "prof_dossier"}.issubset(cbs)


def test_help_text_parity_and_no_phantom_bottle():
    required_cmds = (
        "/battle", "/court", "/bet", "/market", "/auction", "/whale_safe",
        "/raid_oligarch", "/scout", "/pickpocket", "/arrest", "/darknet",
        "/amulet", "nocollage", "/ny_gift", "/ref",
    )
    for lang, pages in (
        ("ru", help_text.HELP_HUB_PAGES_RU),
        ("en", help_text.HELP_HUB_PAGES_EN),
        ("jp", help_text.HELP_HUB_PAGES_JP),
    ):
        joined = "\n".join(pages.values())
        for cmd in required_cmds:
            assert cmd in joined, f"Missing {cmd} in {lang} help_text"
            if cmd != "nocollage":
                assert cmd in pages["all"], f"Missing {cmd} in {lang} help 'all'"
        assert "/bottle" not in joined, f"Phantom /bottle found in {lang} help_text"
        assert "/raid_oligarch" in pages["actions"]
        assert "1,200 ₪" in pages["actions"]
        assert "60 ₪" in pages["actions"]


@pytest.mark.asyncio
async def test_cmd_start_routes_news_channel_deeplinks_without_referral():
    import main as main_mod

    def _mk_msg(payload: str):
        m = MagicMock()
        m.from_user = SimpleNamespace(id=998877, language_code="ru")
        m.chat = SimpleNamespace(id=998877, type="private")
        m.text = f"/start {payload}"
        m.caption = None
        m.answer = AsyncMock()
        return m

    with patch.object(main_mod, "cmd_casino_hub", AsyncMock()) as m_cas, \
         patch.object(main_mod, "cmd_abu_fund", AsyncMock()) as m_abu, \
         patch("auction_engine.cmd_whale_safe", AsyncMock()) as m_ws, \
         patch("common.referral_engine.process_start_referral", AsyncMock()) as m_ref:
        await main_mod.cmd_start(_mk_msg("casino"), MagicMock(), board_id="b", stream="ru")
        await main_mod.cmd_start(_mk_msg("abu_fund"), MagicMock(), board_id="b", stream="ru")
        await main_mod.cmd_start(_mk_msg("whale_safe"), MagicMock(), board_id="b", stream="ru")
        m_cas.assert_awaited_once()
        m_abu.assert_awaited_once()
        m_ws.assert_awaited_once()
        m_ref.assert_not_awaited()

    msg_post = _mk_msg("post_643500")
    fake_post = {"post_num": 643500, "board_id": "b", "is_shadow": 0, "content": {"text": "<b>hello</b> мир"}}
    with patch("common.database.get_post_by_num", AsyncMock(return_value=fake_post)), \
         patch("common.referral_engine.process_start_referral", AsyncMock()) as m_ref2:
        await main_mod.cmd_start(msg_post, MagicMock(), board_id="b", stream="ru")
        m_ref2.assert_not_awaited()
        txt = msg_post.answer.call_args.args[0]
        assert "Пост #643500" in txt
        assert "&gt;&gt;643500" in txt
        assert "&lt;b&gt;hello&lt;/b&gt;" in txt

    msg_missing = _mk_msg("post_999999")
    with patch("common.database.get_post_by_num", AsyncMock(return_value={"post_num": 999999, "is_shadow": 1})), \
         patch("common.referral_engine.process_start_referral", AsyncMock()) as m_ref3:
        await main_mod.cmd_start(msg_missing, MagicMock(), board_id="b", stream="ru")
        m_ref3.assert_not_awaited()
        assert "не найден или скрыт" in msg_missing.answer.call_args.args[0]
