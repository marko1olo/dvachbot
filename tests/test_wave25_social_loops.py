# -*- coding: utf-8 -*-
"""Wave 25 simulated-anon UX & regression tests for market, bet, court, and battle engines."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest

import battle_engine
import bet_engine
import court_engine
import market_engine
from common.database import get_user_global_balance
from common.db_pool import db_transaction


@pytest.fixture(autouse=True)
def _reset_social_engines():
    bet_engine._active_markets.clear()
    bet_engine._board_active_market.clear()
    bet_engine._user_bet_cooldowns.clear()
    bet_engine._recent_results.clear()

    court_engine._active_trials.clear()
    court_engine._board_active_trial.clear()
    court_engine._user_court_cooldowns.clear()
    court_engine._defendant_court_cooldowns.clear()

    battle_engine._active_battles.clear()
    battle_engine._board_active_battle.clear()
    battle_engine._user_active_battle.clear()
    battle_engine._user_battle_cooldowns.clear()
    battle_engine._in_flight_battle_callers.clear()
    yield
    for m in list(bet_engine._active_markets.values()):
        if m.poll_task and not m.poll_task.done():
            m.poll_task.cancel()
    for t in list(court_engine._active_trials.values()):
        if t.timer_task and not t.timer_task.done():
            t.timer_task.cancel()
    for b in list(battle_engine._active_battles.values()):
        if b.timer_task and not b.timer_task.done():
            b.timer_task.cancel()
    bet_engine._active_markets.clear()
    bet_engine._board_active_market.clear()
    court_engine._active_trials.clear()
    court_engine._board_active_trial.clear()
    battle_engine._active_battles.clear()
    battle_engine._board_active_battle.clear()
    battle_engine._user_active_battle.clear()


async def _seed_user(
    db,
    uid: int,
    balance: float = 0.0,
    *,
    board_id: str = "b",
    active_items: dict | None = None,
    posts_count: int = 5,
) -> None:
    ai_json = json.dumps(active_items or {}, ensure_ascii=False)
    async with db_transaction(db):
        await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)", (board_id, f"/{board_id}/"))
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, active_items, posts_count) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, board_id) DO UPDATE SET balance = excluded.balance, "
            "active_items = excluded.active_items, posts_count = excluded.posts_count",
            (uid, board_id, balance, ai_json, posts_count),
        )


def _cb_buttons(kb) -> list[tuple[str, str]]:
    return [
        (btn.text, btn.callback_data or "")
        for row in kb.inline_keyboard
        for btn in row
    ]


def _make_msg(uid: int, text: str, *, reply_mid: int | None = None) -> MagicMock:
    m = MagicMock()
    m.from_user = SimpleNamespace(id=uid, is_bot=False, username=f"anon_{uid}")
    m.chat = SimpleNamespace(id=uid, type="private")
    m.text = text
    m.caption = None
    m.bot = MagicMock(id=999000, send_message=AsyncMock(), edit_message_text=AsyncMock())
    m.reply = AsyncMock()
    m.answer = AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=8801))
    m.reply_to_message = (
        SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=reply_mid, text="post", caption=None)
        if reply_mid is not None
        else None
    )
    return m


def _make_cb(uid: int, data: str, *, photo: list | None = None) -> MagicMock:
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=uid, is_bot=False, username=f"anon_{uid}")
    cb.data = data
    cb.answer = AsyncMock()
    cb.bot = MagicMock(id=999000, send_message=AsyncMock(), edit_message_text=AsyncMock())
    cb.message = MagicMock()
    cb.message.chat = SimpleNamespace(id=uid, type="private")
    cb.message.message_id = 8801
    cb.message.photo = photo if photo is not None else []
    cb.message.edit_text = AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=8801))
    cb.message.answer = AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=8802))
    return cb


@pytest.mark.asyncio
async def test_market_empty_hub_sell_wizard_counts_and_single_answer(isolated_test_db):
    db = isolated_test_db
    await market_engine.ensure_market_schema(db)
    now = time.time()
    seller_inv = {
        "knife_gun": True,
        "extinguisher_obep": True,
        "extinguisher_obep_charges": 2,
        "owned_hat_helmet": True,
        "hat_helmet_is_permanent": True,
        "hat_helmet_durability": 60.0,
        "owned_hat_tophat": True,
        "hat_tophat_is_permanent": True,
        "hat_tophat_durability": 0.0,
        "hat_tophat_broken": True,
        "owned_body_leather": True,
        "body_leather_expires": now - 100,
        "shield_until": now - 10,
        "shield_gun": True,
        "tinfoil_until": now - 10,
    }
    await _seed_user(db, 1101, 500.0, active_items=seller_inv)
    await _seed_user(db, 1102, 100.0, active_items={})
    await _seed_user(db, 1103, 1000.0, active_items={})

    # 1. Empty /market shows live (0) counters, primary sell CTA, auc/pulse links
    rendered: list[tuple[str, object]] = []

    async def _cap_render(_target, text, kb, category="market", prefer_banner=True):
        rendered.append((text, kb))

    with patch("market_engine._render_market_view", side_effect=_cap_render):
        await market_engine.cmd_market(_make_msg(1101, "/market"), board_id="b")
    hub_text, hub_kb = rendered[-1]
    hub_btns = _cb_buttons(hub_kb)
    hub_cbs = {cb for _, cb in hub_btns}
    assert "пуста" in hub_text.lower()
    assert "market_sell_menu" in hub_cbs
    assert "auc_page:1" in hub_cbs
    assert "shub:menu" in hub_cbs
    assert any("(0)" in lbl for lbl, cb in hub_btns if cb == "market_cat:all:price_asc:1")

    # 2. Sellable list drops broken/expired gear while keeping live items
    sellable_ids = {sid for sid, _, _ in market_engine.get_user_sellable_items_list(seller_inv)}
    assert {"knife", "extinguisher_obep", "hat_helmet"}.issubset(sellable_ids)
    assert "hat_tophat" not in sellable_ids
    assert "body_leather" not in sellable_ids
    assert "shield" not in sellable_ids
    assert "tinfoil" not in sellable_ids

    # 3. /sell knife (owned, no price) -> 1-tap dynamic presets; /sell partyvan (unowned) -> honest hint
    with patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)):
        m_owned = _make_msg(1101, "/sell knife")
        await market_engine.cmd_sell(m_owned, board_id="b")
        owned_cbs = {cb for _, cb in _cb_buttons(m_owned.answer.call_args.kwargs["reply_markup"])}
        assert {"market_do_sell:knife:150", "market_do_sell:knife:210", "market_do_sell:knife:270"}.issubset(owned_cbs)

        m_missing = _make_msg(1101, "/sell partyvan")
        await market_engine.cmd_sell(m_missing, board_id="b")
        assert "нет в доступном" in m_missing.answer.call_args.args[0].lower()
        assert "market_sell_menu" in {cb for _, cb in _cb_buttons(m_missing.answer.call_args.kwargs["reply_markup"])}

    # 4. Empty inventory /sell links to lootboxes + canonical work_main_hub
    with patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)), \
         patch("market_engine._render_market_view", side_effect=_cap_render):
        await market_engine.cmd_sell(_make_msg(1102, "/sell"), board_id="b")
    empty_sell_cbs = {cb for _, cb in _cb_buttons(rendered[-1][1])}
    assert "shop_cat_lootbox" in empty_sell_cbs
    assert "work_main_hub" in empty_sell_cbs

    # 5. List weapon + clothing + multi-charge extinguisher, inspect live badges & buyer deficit
    ok1, lot_h, err1 = await market_engine.create_market_listing(db, 1101, "b", "hat_helmet", 420.0)
    ok2, lot_e, err2 = await market_engine.create_market_listing(db, 1101, "b", "extinguisher_obep", 1200.0)
    assert ok1 and ok2, (err1, err2)

    with patch("market_engine._render_market_view", side_effect=_cap_render):
        await market_engine.cmd_market(_make_msg(1101, "/market"), board_id="b")
    filled_text, filled_kb = rendered[-1]
    assert "Активных лотов:</b> <b>2</b>" in filled_text
    assert "твоих: <b>2</b>" in filled_text
    assert any("Мои лоты (2)" in lbl for lbl, _ in _cb_buttons(filled_kb))

    with patch("market_engine._render_market_view", side_effect=_cap_render):
        await market_engine.cb_market_cat(_make_cb(1102, "market_cat:all:price_asc:1"), board_id="b")
    cat_text, cat_kb = rendered[-1]
    assert "✨∞" in cat_text
    assert "🔧60%" in cat_text
    assert "🔋2з" in cat_text

    # Empty category offers direct sell + "all lots" cross-link
    with patch("market_engine._render_market_view", side_effect=_cap_render):
        await market_engine.cb_market_cat(_make_cb(1102, "market_cat:lootbox:price_asc:1"), board_id="b")
    emp_cat_cbs = {cb for _, cb in _cb_buttons(rendered[-1][1])}
    assert "market_sell_menu" in emp_cat_cbs
    assert "market_cat:all:price_asc:1" in emp_cat_cbs

    # Poor buyer sees exact deficit on lot card; rich buyer buys and callback answered ONCE
    with patch("market_engine._render_market_view", side_effect=_cap_render):
        await market_engine.cb_market_lot(_make_cb(1102, f"market_lot:{lot_h['id']}:all:price_asc:1"), board_id="b")
    assert "320.00 ₪" in rendered[-1][0]

    cb_buy = _make_cb(1103, f"market_buy:{lot_h['id']}")
    with patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)), \
         patch("market_engine.notify_seller_lot_sold", AsyncMock(return_value=True)), \
         patch("market_engine._render_market_view", side_effect=_cap_render):
        await market_engine.cb_market_buy(cb_buy, board_id="b")
    cb_buy.answer.assert_awaited_once()
    assert await get_user_global_balance(db, 1103) == 580.0

    # Seller cancels remaining lot — callback answered ONCE
    cb_cancel = _make_cb(1101, f"market_cancel:{lot_e['id']}")
    with patch("market_engine._render_market_view", side_effect=_cap_render):
        await market_engine.cb_market_cancel(cb_cancel, board_id="b")
    cb_cancel.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_bet_ux_odds_news_guard_photo_fallback_and_closed_refresh(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 2101, 500.0)
    await _seed_user(db, 2102, 50.0)
    now = time.time()
    async with db_transaction(db):
        await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('news', '/news/')")
        for i in range(30):
            await db.execute(
                "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) "
                "VALUES (?, 'news', ?, ?, ?, 0)",
                (9000 + i, 5000 + i, json.dumps({"text": "x"}), now - 60),
            )

    # Owner rule: never spam news channel with bet promos
    assert await bet_engine.maybe_autoseed_peak_bet_market(MagicMock(), board_id="news", now_ts=now) is None
    assert await bet_engine.maybe_autoseed_peak_bet_market(MagicMock(), board_id="announcements", now_ts=now) is None

    # Crisp empty hub + cross-links + spicy custom example
    hub_text = bet_engine._format_hub_text("b", None)
    assert "Сгорит ли тред за час?" in hub_text
    hub_cbs = {cb for _, cb in _cb_buttons(bet_engine._build_hub_keyboard(None))}
    assert {"bet:preset:even_odd", "bet:preset:double", "bet:preset:ai_roast", "court:info", "battle:hub"}.issubset(hub_cbs)

    # Photo banner fallback on cb_bet_hub
    cb_photo = _make_cb(2101, "bet:hub", photo=[SimpleNamespace(file_id="ph_1")])
    with patch("bet_engine._check_mute_state", AsyncMock(return_value=(False, False))):
        await bet_engine.cb_bet_hub(cb_photo, board_id="b")
    cb_photo.message.edit_text.assert_not_awaited()
    cb_photo.message.answer.assert_awaited_once()

    # Closed refresh gracefully switches back to hub instead of dead toast
    cb_dead = _make_cb(2101, "bet:refresh:gone1234")
    await bet_engine.cb_bet_refresh(cb_dead, board_id="b")
    cb_dead.message.edit_text.assert_awaited_once()
    assert "bet:preset:even_odd" in {cb for _, cb in _cb_buttons(cb_dead.message.edit_text.call_args.kwargs["reply_markup"])}

    # Live market shows 1-sided refund hint first, then implied odds once both sides staked
    m = bet_engine.BetMarket(
        market_id="odds1234",
        board_id="b",
        market_type="custom",
        creator_id=2103,
        question="Доживёт ли тред?",
        option_a="Да",
        option_b="Нет",
        created_at=now,
        bet_close_at=now + 300,
        expires_at=now + 420,
    )
    bet_engine._active_markets[m.market_id] = m
    bet_engine._board_active_market["b"] = m.market_id
    m.bet_sides = {2101: "a"}
    m.bet_amounts = {2101: 200}
    assert "100% возврат" in bet_engine._format_market_card(m)
    m.bet_sides[2104] = "b"
    m.bet_amounts[2104] = 200
    assert "x1.80" in bet_engine._format_market_card(m)

    # Insufficient balance toast points to /work
    cb_poor = _make_cb(2102, "bet:pick:odds1234:b:100")
    with patch("bet_engine._check_mute_state", AsyncMock(return_value=(False, False))):
        await bet_engine.cb_bet_pick(cb_poor, board_id="b")
    assert "/work" in cb_poor.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_court_live_entry_quorum_refresh_photo_fallback_and_free_vote_hint(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 3101, 50.0, posts_count=5)
    await _seed_user(db, 3102, 1000.0, posts_count=5)

    # Idle non-reply /court shows cross-links to bet & battle
    with patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False))):
        m_idle = _make_msg(3101, "/court", reply_mid=None)
        await court_engine.cmd_court(m_idle, board_id="b")
    idle_cbs = {cb for _, cb in _cb_buttons(m_idle.reply.call_args.kwargs["reply_markup"])}
    assert {"bet:hub", "battle:hub", "menu_main"}.issubset(idle_cbs)

    # Unmapped reply gives targeted guidance
    with patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("court_engine._resolve_reply_target", AsyncMock(return_value=(None, None, None))):
        m_bad_reply = _make_msg(3101, "/court", reply_mid=777)
        await court_engine.cmd_court(m_bad_reply, board_id="b")
    assert "именно на пост живого анона" in m_bad_reply.reply.call_args.args[0]

    # Active trial: bare /court shows live trial card directly!
    now = time.time()
    trial = court_engine.CourtTrial(
        trial_id="crt25001",
        board_id="b",
        post_num=501,
        defendant_id=3199,
        initiator_id=3102,
        excerpt="тейк дня",
        created_at=now,
        expires_at=now + 240,
    )
    court_engine._active_trials[trial.trial_id] = trial
    court_engine._board_active_trial["b"] = trial.trial_id

    with patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False))):
        m_live = _make_msg(3101, "/court", reply_mid=None)
        await court_engine.cmd_court(m_live, board_id="b")
    live_text = m_live.reply.call_args.args[0]
    live_cbs = {cb for _, cb in _cb_buttons(m_live.reply.call_args.kwargs["reply_markup"])}
    assert "ещё 3 гол." in live_text
    assert f"court:refresh:{trial.trial_id}" in live_cbs

    # Refresh button falls back to answer() when TelegramBadRequest happens on edit_text
    cb_ref = _make_cb(3101, f"court:refresh:{trial.trial_id}")
    cb_ref.message.edit_text = AsyncMock(
        side_effect=TelegramBadRequest(method=MagicMock(), message="Bad Request: there is no text in the message to edit")
    )
    await court_engine.cb_court_refresh(cb_ref, board_id="b")
    cb_ref.message.answer.assert_awaited_once()

    # Insufficient balance toast reminds about free vote
    cb_poor_bet = _make_cb(3101, f"court:bet:{trial.trial_id}:guilty")
    with patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False))):
        await court_engine.cb_court_action(cb_poor_bet, board_id="b")
    assert "бесплатный голос" in cb_poor_bet.answer.call_args.args[0].lower()

    # Quorum reached flips status badge cleanly
    trial.votes = {3101: "guilty", 3102: "guilty", 3103: "innocent"}
    assert "кворум собран" in court_engine._format_trial_card(trial)


@pytest.mark.asyncio
async def test_battle_ux_explains_643530_and_photo_banner_fallback(isolated_test_db):
    hub_text = battle_engine._format_hub_text("b")
    assert "ПРОЖАРКА 1 НА 1" in hub_text
    assert "голосовое (ГС)" in hub_text
    assert "ИИ-судья" in hub_text
    assert "/battle 0" in hub_text
    hub_cbs = {cb for _, cb in _cb_buttons(battle_engine._build_hub_keyboard())}
    assert {"bet:hub", "court:info", "battle:hub"}.issubset(hub_cbs)

    # Photo banner fallback #1: message has real photo list -> skip edit_text, call answer()
    cb_photo = _make_cb(4101, "battle:hub", photo=[SimpleNamespace(file_id="ph_banner")])
    await battle_engine.cb_battle_hub(cb_photo, board_id="b")
    cb_photo.message.edit_text.assert_not_awaited()
    cb_photo.message.answer.assert_awaited_once()

    # Photo banner fallback #2: edit_text raises TelegramBadRequest -> falls back to answer()
    cb_err = _make_cb(4101, "battle:hub")
    cb_err.message.edit_text = AsyncMock(
        side_effect=TelegramBadRequest(method=MagicMock(), message="Bad Request: there is no text in the message to edit")
    )
    await battle_engine.cb_battle_hub(cb_err, board_id="b")
    cb_err.message.answer.assert_awaited_once()

    # "message is not modified" MUST stay silent (no duplicate answer spam)
    cb_noop = _make_cb(4101, "battle:hub")
    cb_noop.message.edit_text = AsyncMock(
        side_effect=TelegramBadRequest(method=MagicMock(), message="Bad Request: message is not modified")
    )
    await battle_engine.cb_battle_hub(cb_noop, board_id="b")
    cb_noop.message.answer.assert_not_awaited()

    # Challenge & result cards are self-explanatory and invite rematch
    now = time.time()
    b = battle_engine.BattleDuel(
        battle_id="btl25001",
        board_id="b",
        post_num=643530,
        challenger_id=4101,
        opponent_id=4102,
        stake=250,
        excerpt="че за голосовй баттлл?",
        created_at=now,
        accept_expires_at=now + 180,
        challenger_label="Анон [Кек1]",
        opponent_label="Анон [Лол2]",
        challenger_line="первый панч",
        opponent_line="второй панч",
    )
    accept_lbl = _cb_buttons(battle_engine._build_challenge_keyboard(b))[0][0]
    assert "250 ₪" in accept_lbl
    assert "ГС или текстом" in battle_engine._format_challenge_card(b)
    res_card = battle_engine._format_result_card(
        b, {"outcome": "challenger", "judge_id": "cyberchad", "verdict": "жёсткий панч", "total_pot": 500, "payout": 450, "abu_burn": 50}
    )
    assert "/battle 250" in res_card
    assert "/battle 0" in res_card

    # Replying /battle to an unmapped message gives targeted explanation + hub
    with patch("battle_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("battle_engine._resolve_reply_target", AsyncMock(return_value=(None, None, None))):
        m_bad = _make_msg(4101, "/battle", reply_mid=999)
        await battle_engine.cmd_battle(m_bad, board_id="b")
    assert "Не нашёл этот пост" in m_bad.reply.call_args.args[0]
