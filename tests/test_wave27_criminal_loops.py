# -*- coding: utf-8 -*-
"""
Wave 27 regression & cohesion tests for criminal_syndicate_engine.py:
1. safe_resolve_target skips bot replies (no scouting/pickpocketing the bot).
2. execute_scout guards self-target, missing target, concurrent in-flight calls,
   isolated target (0 deducted), preserves 5G-jammer burn contract, and enriches dossier.
3. cmd_scout supports /скаут alias, distinguishes bad arg vs missing reply, and attaches cross-loop buttons.
4. format_jail_board hides shadow mutes (both caller stealth and Top-10 list) and keeps real arrest mutes.
5. _truncate_board_html cuts on newline boundaries without breaking HTML tags.
6. Darknet callbacks enforce menu owner, shadow-mute stealth, isolation/mute rules (allowing arrest-escape buys),
   and expose cross-loop navigation (launder_hub, /heist, /loan, /wanted, /jail, /work, /bank, /market, /auction).
7. cmd_fake_passport & cmd_lawyer preserve items when caller is already clean (0★ / no arrest).
8. execute_pickpocket reports dynamic lockpick price for wealthy users.
"""

from __future__ import annotations

import json
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import types
from aiogram.filters import Command

import common.bot_helpers as bot_helpers
import criminal_syndicate_engine as cse
from common.anon_identity import get_anon_id


def _extract_callbacks(kb) -> set[str]:
    if not kb:
        return set()
    return {
        btn.callback_data
        for row in kb.inline_keyboard
        for btn in row
        if btn.callback_data
    }


def _make_msg(uid: int, text: str, *, chat_id: int | None = None, chat_type: str = "private") -> MagicMock:
    msg = MagicMock(spec=types.Message)
    msg.from_user = SimpleNamespace(id=uid, is_bot=False)
    msg.chat = SimpleNamespace(id=uid if chat_id is None else chat_id, type=chat_type)
    msg.message_id = 100
    msg.text = text
    msg.caption = None
    msg.reply_to_message = None
    sent = MagicMock()
    sent.chat = msg.chat
    sent.message_id = 101
    msg.answer = AsyncMock(return_value=sent)
    msg.bot = MagicMock()
    msg.bot.send_message = AsyncMock()
    return msg


def _make_cb(uid: int, data: str, *, chat_id: int = -100777, chat_type: str = "supergroup", msg_id: int = 55) -> MagicMock:
    cb = MagicMock(spec=types.CallbackQuery)
    cb.id = f"cb_{uid}_{data}"
    cb.from_user = SimpleNamespace(id=uid, is_bot=False)
    cb.data = data
    cb.answer = AsyncMock()
    cb.bot = MagicMock()
    msg = MagicMock(spec=types.Message)
    msg.chat = SimpleNamespace(id=chat_id, type=chat_type)
    msg.message_id = msg_id
    msg.board_id = "b"
    msg.photo = None
    msg.caption = None
    msg.reply_to_message = None
    msg.edit_text = AsyncMock()
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()
    cb.message = msg
    return cb


@pytest.mark.asyncio
async def test_safe_resolve_target_ignores_bot_reply_without_post_copy(isolated_test_db):
    msg = _make_msg(927001, "/scout")
    msg.reply_to_message = SimpleNamespace(
        chat=SimpleNamespace(id=927001),
        message_id=999999,
        from_user=SimpleNamespace(id=777000111, is_bot=True),
        forward_from=None,
    )
    resolved = await cse.safe_resolve_target(msg, db=isolated_test_db)
    assert resolved is None

    # Non-bot reply still resolves normally
    msg.reply_to_message.from_user = SimpleNamespace(id=927002, is_bot=False)
    resolved_human = await cse.safe_resolve_target(msg, db=isolated_test_db)
    assert resolved_human == 927002


@pytest.mark.asyncio
async def test_execute_scout_guards_and_enriched_dossier(isolated_test_db):
    db = isolated_test_db
    cse.scout_cooldowns.clear()
    cse._SCOUT_IN_FLIGHT.clear()
    thief, target, iso_target = 927010, 927011, 927012

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'b', 5000.0, '{}', 0)",
        (thief,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'b', 80000.0, ?, 0)",
        (target, json.dumps({"wanted_stars": 2, "bounty_pool": 10000.0, "dirty_balance": 12000.0, "wanted_updated_at": time.time()})),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'b', 50000.0, '{}', 1)",
        (iso_target,),
    )
    await db.commit()

    # Self-target refused with 0 charge
    ok_self, _, meta_self = await cse.execute_scout(db, thief, thief, "b")
    assert ok_self is False and meta_self.get("self_target") is True

    # Missing target refused with 0 charge
    ok_miss, miss_msg, meta_miss = await cse.execute_scout(db, thief, 999888777, "b")
    assert ok_miss is False and meta_miss.get("target_not_found") is True
    assert "0 ₪ списано" in miss_msg

    # In-flight duplicate blocked with 0 charge
    cse._SCOUT_IN_FLIGHT.add((thief, target))
    try:
        ok_inf, _, meta_inf = await cse.execute_scout(db, thief, target, "b")
        assert ok_inf is False and meta_inf.get("in_flight") is True
    finally:
        cse._SCOUT_IN_FLIGHT.discard((thief, target))

    # Isolated target refused with 0 charge & masked tag
    ok_iso, iso_msg, meta_iso = await cse.execute_scout(db, thief, iso_target, "b")
    assert ok_iso is False and meta_iso.get("isolated") is True
    assert get_anon_id(iso_target) not in iso_msg
    assert "0 ₪ списано" in iso_msg
    assert "/isolation" in iso_msg

    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (thief,)) as cur:
        assert (await cur.fetchone())[0] == pytest.approx(5000.0)

    # Successful scout discloses wanted bounty + dirty cash + deducts exact dynamic cost once
    expected_cost = cse.calculate_scout_cost(5000.0)
    ok_s, dossier, meta_s = await cse.execute_scout(db, thief, target, "b", roll=0.10)
    assert ok_s is True
    assert meta_s["scout_cost"] == expected_cost
    assert meta_s["wanted_stars"] == 2
    assert "В розыске:" in dossier and "/arrest" in dossier
    assert "грязный кэш" in dossier
    assert "/pickpocket" in dossier and "/chloroform" in dossier

    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (thief,)) as cur:
        assert (await cur.fetchone())[0] == pytest.approx(5000.0 - expected_cost)

    # Existing 5G-jammer contract preserved (burns scout_cost)
    await db.execute(
        "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = 'b'",
        (json.dumps({"jammer_until": time.time() + 3600}), target),
    )
    await db.commit()
    bal_before_jam = 5000.0 - expected_cost
    jam_cost = cse.calculate_scout_cost(bal_before_jam)
    ok_j, jam_msg, meta_j = await cse.execute_scout(db, thief, target, "b")
    assert ok_j is False and meta_j.get("jammed") is True
    assert "СИГНАЛ ЗАГЛУШЕН" in jam_msg
    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (thief,)) as cur:
        assert (await cur.fetchone())[0] == pytest.approx(bal_before_jam - jam_cost)


@pytest.mark.asyncio
async def test_cmd_scout_alias_bad_arg_and_crosslink_buttons(isolated_test_db):
    db = isolated_test_db
    cse.scout_cooldowns.clear()
    scout_cmds = set()
    for handler in cse.criminal_router.message.handlers:
        if handler.callback.__name__ == "cmd_scout":
            for flt in handler.filters:
                if isinstance(flt.callback, Command):
                    scout_cmds.update(c.lower() for c in flt.callback.commands)
    assert {"scout", "скаут", "шмон", "разведка"}.issubset(scout_cmds)

    broke, rich, target = 927020, 927021, 927022
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 20.0, '{}')", (broke,))
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 5000.0, ?)",
        (rich, json.dumps({"dirty_balance": 2000.0})),
    )
    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 9000.0, '{}')", (target,))
    await db.commit()

    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)):
        # Bad argument gives clear unknown-tag message
        msg_bad = _make_msg(rich, "/scout НесуществующийТег9")
        await cse.cmd_scout(msg_bad, board_id="b")
        bad_txt = msg_bad.answer.call_args.args[0]
        assert "КОГО ШМОНАТЬ-ТО" in bad_txt
        assert "НесуществующийТег9" in bad_txt

        # Insufficient funds attaches work/loan/bank buttons
        msg_broke = _make_msg(broke, f"/scout {target}")
        await cse.cmd_scout(msg_broke, board_id="b")
        broke_kb = msg_broke.answer.call_args.kwargs.get("reply_markup")
        assert {"work_main_hub", "loan_hub", "bank_main_hub"}.issubset(_extract_callbacks(broke_kb))

        # Success with dirty_balance attaches darknet + launder + work buttons
        msg_ok = _make_msg(rich, f"/scout {target}")
        with patch.object(cse.random, "random", return_value=0.10):
            await cse.cmd_scout(msg_ok, board_id="b")
        ok_kb = msg_ok.answer.call_args.kwargs.get("reply_markup")
        assert {"darknet_hub", "launder_hub", "work_main_hub"}.issubset(_extract_callbacks(ok_kb))


@pytest.mark.asyncio
async def test_format_jail_board_hides_shadow_mutes_and_truncates_safely(isolated_test_db):
    db = isolated_test_db
    now = time.time()
    shadow_uid, arrested_uid, iso_arrested_uid = 927030, 927031, 927032
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute("INSERT INTO Users (user_id, board_id, is_isolated) VALUES (?, 'b', 0)", (shadow_uid,))
    await db.execute("INSERT INTO Users (user_id, board_id, is_isolated) VALUES (?, 'b', 0)", (arrested_uid,))
    await db.execute("INSERT INTO Users (user_id, board_id, is_isolated) VALUES (?, 'b', 1)", (iso_arrested_uid,))
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (?, 'b', 'shadow', '', ?, 'Скрытый бан')",
        (shadow_uid, 4102444800.0),
    )
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (?, 'b', 'arrest', '', ?, 'Арест дружинниками (2★)')",
        (arrested_uid, now + 1800),
    )
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (?, 'b', 'arrest', '', ?, 'Арест дружинниками (1★)')",
        (iso_arrested_uid, now + 900),
    )
    await db.commit()

    txt = await cse.format_jail_board(db, caller_id=shadow_uid)
    assert "ТЫ НАХОДИШЬСЯ ПОД АРЕСТОМ" not in txt
    assert get_anon_id(shadow_uid) not in txt
    assert "Скрытый бан" not in txt
    assert get_anon_id(arrested_uid) in txt
    assert get_anon_id(iso_arrested_uid) not in txt
    assert "Анон" in txt

    # HTML-safe newline truncation
    long_board = "\n".join(f"<b>{i}.</b> [<code>TAG{i:02d}</code>] — длинная строка ареста" for i in range(60))
    trunc = cse._truncate_board_html(long_board, limit=500)
    assert len(trunc) <= 500
    assert trunc.count("<b>") == trunc.count("</b>")
    assert trunc.count("<code>") == trunc.count("</code>")


@pytest.mark.asyncio
async def test_darknet_callbacks_guards_and_crosslink_ui(isolated_test_db):
    db = isolated_test_db
    owner, stranger, jailed = 927040, 927041, 927042
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 10000.0, ?)",
        (owner, json.dumps({"dirty_balance": 5000.0, "wanted_stars": 2, "bounty_pool": 10000.0})),
    )
    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 10000.0, '{}')", (stranger,))
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 10000.0, ?)",
        (jailed, json.dumps({"wanted_stars": 3, "bounty_pool": 15000.0})),
    )
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (?, 'b', 'arrest', '', ?, 'Арест дружинниками (3★)')",
        (jailed, time.time() + 1800),
    )
    await db.commit()

    kb = cse.build_darknet_keyboard(10000.0)
    assert len(kb.inline_keyboard) == 5
    assert {"darknet_refresh", "launder_hub", "darknet_open_shop"}.issubset(_extract_callbacks(kb))

    menu_txt = cse.build_darknet_menu_text(10000.0, {"dirty_balance": 5000.0, "wanted_stars": 2, "bounty_pool": 10000.0})
    assert "/launder" in menu_txt and "/bribe_cop" in menu_txt and "/heist" in menu_txt and "/loan" in menu_txt

    # Unknown item lists all 8 catalog items
    ok_unk, msg_unk, _ = await cse.handle_darknet_item_buy(db, owner, "b", "unknown_xyz")
    assert ok_unk is False
    assert "fake_passport" in msg_unk and "lawyer" in msg_unk

    # Bind group menu message to owner
    bot_helpers.track_menu_owner(-100777, 55, owner)

    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)):
        # Stranger blocked on buy, hub, refresh
        for cb_fn, cb_data in (
            (cse.cb_darknet_buy, "darknet_buy_lockpick"),
            (cse.cb_darknet_hub, "darknet_hub"),
            (cse.cb_darknet_refresh, "darknet_refresh"),
        ):
            cb_s = _make_cb(stranger, cb_data)
            await cb_fn(cb_s, board_id="b")
            assert cb_s.answer.call_args.kwargs.get("show_alert") is True
            assert "чужое меню" in cb_s.answer.call_args.args[0]

        # Arrested owner CAN buy escape item (lawyer) via callback
        cb_jailed = _make_cb(jailed, "darknet_buy_lawyer", chat_id=jailed, chat_type="private", msg_id=88)
        await cse.cb_darknet_buy(cb_jailed, board_id="b")
        assert "✅" in cb_jailed.answer.call_args.args[0]
        async with db.execute("SELECT COUNT(*) FROM Mutes WHERE user_id = ? AND mute_type = 'arrest'", (jailed,)) as cur:
            assert (await cur.fetchone())[0] == 0

    # Shadow-muted user gets silent empty answer on buy
    cb_sm = _make_cb(owner, "darknet_buy_lockpick", chat_id=owner, chat_type="private", msg_id=89)
    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=True)):
        await cse.cb_darknet_buy(cb_sm, board_id="b")
    assert cb_sm.answer.call_args.args == ()


@pytest.mark.asyncio
async def test_fake_passport_lawyer_preserve_when_clean_and_dynamic_pickpocket_price(isolated_test_db):
    db = isolated_test_db
    clean_uid, whale_uid = 927050, 927051
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 1000.0, ?)",
        (clean_uid, json.dumps({"fake_passport": 1, "lawyer": 1, "wanted_stars": 0})),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 1000000.0, '{}')",
        (whale_uid,),
    )
    await db.commit()

    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)):
        m_pass = _make_msg(clean_uid, "/fake_passport")
        await cse.cmd_fake_passport(m_pass, board_id="b")
        assert "0★" in m_pass.answer.call_args.args[0] and "сохранён" in m_pass.answer.call_args.args[0]

        m_law = _make_msg(clean_uid, "/lawyer")
        await cse.cmd_lawyer(m_law, board_id="b")
        assert "сохранена" in m_law.answer.call_args.args[0]

        items_after = await cse.load_user_active_items(db, clean_uid, "b")
        assert items_after["fake_passport"] == 1
        assert items_after["lawyer"] == 1

        # Wealthy thief without lockpick sees dynamic price (2,400 ₪), not hardcoded 400 ₪
        ok_pp, msg_pp, meta_pp = await cse.execute_pickpocket(db, whale_uid, clean_uid, "b")
        assert ok_pp is False and meta_pp.get("no_lockpick") is True
        expected_lp = cse.get_darknet_item_price("lockpick", 1000000.0)
        assert f"{expected_lp:,} ₪" in msg_pp

        # /wanted and /jail attach verified crosslink keyboards
        m_w = _make_msg(clean_uid, "/wanted")
        await cse.cmd_wanted(m_w, board_id="b")
        assert {"darknet_hub", "launder_hub", "work_main_hub", "bank_main_hub"}.issubset(
            _extract_callbacks(m_w.answer.call_args.kwargs.get("reply_markup"))
        )
        m_j = _make_msg(clean_uid, "/jail")
        await cse.cmd_jail(m_j, board_id="b")
        assert {"darknet_hub", "work_main_hub", "bank_main_hub"}.issubset(
            _extract_callbacks(m_j.answer.call_args.kwargs.get("reply_markup"))
        )


def test_criminal_engine_has_no_nested_code_tags():
    nested_re = re.compile(r"<code>[^<\n]*<code>|<code>\s*\[<code>")
    with open("criminal_syndicate_engine.py", "r", encoding="utf-8") as f:
        for ln, line in enumerate(f, 1):
            assert not nested_re.search(line), f"Nested <code> at L{ln}: {line.strip()}"
