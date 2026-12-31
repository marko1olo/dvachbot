# -*- coding: utf-8 -*-
"""Lightweight wiring tests for /court, /bet, /battle, /ny_gift, /amulet integration."""
from __future__ import annotations

import pathlib
import re
import sys
import time
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import casino_engine
import court_engine
import help_text
import main

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _read_main_src() -> str:
    return (ROOT / "main.py").read_text(encoding="utf-8")


def test_router_registration_order_before_fallback_and_message_router():
    """bet_router and battle_router must follow court_router and precede _fallback_router & message_router."""
    src = _read_main_src()
    included_routers = re.findall(r"^\s*dp\.include_router\((\w+)\)", src, flags=re.MULTILINE)

    for name in ("court_router", "bet_router", "battle_router", "_fallback_router", "message_router"):
        assert name in included_routers, f"Missing dp.include_router({name}) in main.py"

    idx = {name: included_routers.index(name) for name in included_routers}
    assert idx["court_router"] < idx["bet_router"] < idx["battle_router"]
    assert idx["battle_router"] < idx["_fallback_router"] < idx["message_router"]


@pytest.mark.asyncio
async def test_setup_bot_commands_exact_100_unique_and_swapped_slots():
    """setup_bot_commands must register exactly 100 unique commands including the 5 new chaos/event slots."""
    mock_bot = MagicMock()
    mock_bot.set_my_commands = AsyncMock(return_value=True)
    with patch("main.ADMIN_IDS", [111222]):
        await main.setup_bot_commands({"b": mock_bot})

    user_commands = mock_bot.set_my_commands.call_args_list[0].args[0]
    names = [c.command for c in user_commands]

    assert len(user_commands) == 100, f"Expected exactly 100 BotCommands, got {len(user_commands)}"
    assert len(names) == len(set(names)), f"Duplicate BotCommands found: {[n for n in set(names) if names.count(n) > 1]}"

    name_set = set(names)
    expected_new = {
        "court": "⚖️ Народный суд /b/ (ставка 250₪, реплай)",
        "bet": "📈 Анонимный тотализатор треда",
        "battle": "🎤 Голосовой баттл 1v1 (реплай)",
        "ny_gift": "🎄 Новогодний подарок 2027",
        "amulet": "🧿 Оберег от Киберчеда (5 стилей)",
    }
    cmd_map = {c.command: c.description for c in user_commands}
    for cmd, desc in expected_new.items():
        assert cmd in name_set, f"Missing /{cmd} in autocomplete menu"
        assert cmd_map[cmd] == desc

    for freed in ("voteban", "dice", "gopnik", "gatari", "furry"):
        assert freed not in name_set, f"/{freed} should have freed an autocomplete slot"
    assert "paydebt" in name_set


def test_discovery_menus_rates_casino_and_broadcast_wire_chaos_buttons():
    """Quick menu (RU/EN/JP), /rates, casino hub, and economy broadcast must surface /court, /bet, /battle."""
    for lang in ("ru", "en", "jp"):
        kb = main.get_quick_menu_keyboard("b", stream=lang)
        cbs = {btn.callback_data for row in kb.inline_keyboard for btn in row}
        assert {"bet:hub", "battle:hub", "court:info"} <= cbs

    rates_text, rates_kb = main._get_tgach_rates_content()
    for token in ("/court", "/bet", "/battle"):
        assert token in rates_text
    rates_cbs = {btn.callback_data for row in rates_kb.inline_keyboard for btn in row}
    assert {"bet:hub", "battle:hub"} <= rates_cbs

    cas_kb = casino_engine.get_casino_hub_keyboard()
    cas_cbs = {btn.callback_data for row in cas_kb.inline_keyboard for btn in row}
    assert {"bet:hub", "battle:hub", "court:info"} <= cas_cbs

    # Inspect periodic_economy_broadcast source cleanly without starting infinite loop
    src = _read_main_src()
    start = src.index("async def periodic_economy_broadcast():")
    next_def = src.find("\nasync def ", start + 1)
    fn_src = src[start:] if next_def == -1 else src[start:next_def]
    for token in ("/court", "/bet", "/battle", "/ny_gift", "/amulet", "bet:hub", "court:info", "battle:hub"):
        assert token in fn_src, f"Missing {token!r} in periodic_economy_broadcast"


def test_help_text_ru_en_jp_chaos_wiring_and_limits():
    """All 3 languages must mention /court, /bet, /battle across target sections with balanced HTML."""
    for lang, pages in (
        ("RU", help_text.HELP_HUB_PAGES_RU),
        ("EN", help_text.HELP_HUB_PAGES_EN),
        ("JP", help_text.HELP_HUB_PAGES_JP),
    ):
        assert len(pages["main"]) <= 1000
        for key in ("main", "economy", "casino", "duel", "actions", "all"):
            txt = pages[key]
            assert len(txt) <= 4096, f"{lang}:{key} exceeds 4096 ({len(txt)})"
            assert "/bet" in txt and "/battle" in txt, f"{lang}:{key} missing /bet or /battle"
            if key in ("main", "duel", "actions", "all"):
                assert "/court" in txt, f"{lang}:{key} missing /court"
            for tag in ("b", "i", "code", "pre", "a"):
                assert txt.count(f"<{tag}>") + txt.count(f"<{tag} ") == txt.count(f"</{tag}>"), (
                    f"Unbalanced <{tag}> in {lang}:{key}"
                )


@pytest.mark.asyncio
async def test_refund_all_pending_escrows_calls_bet_and_battle_refunds():
    """Graceful shutdown must invoke court, bet, and battle refund hooks safely."""
    import asyncio
    import shared_state

    rr_mod = ModuleType("russian_roulette_pvp")
    rr_mod.active_rr_games = {}  # type: ignore[attr-defined]
    rr_mod.rr_lock = asyncio.Lock()  # type: ignore[attr-defined]

    dice_mod = ModuleType("dice_duel_engine")
    dice_mod.active_dice_games = {}  # type: ignore[attr-defined]
    dice_mod.dice_engine_lock = asyncio.Lock()  # type: ignore[attr-defined]

    ttt_mod = ModuleType("ttt_engine")
    ttt_mod.active_ttt_games = {}  # type: ignore[attr-defined]
    ttt_mod.ttt_lock = asyncio.Lock()  # type: ignore[attr-defined]

    court_mod = ModuleType("court_engine")
    court_mod.refund_all_active_court_bets = AsyncMock(return_value=1)  # type: ignore[attr-defined]
    bet_mod = ModuleType("bet_engine")
    bet_mod.refund_all_active_bets = AsyncMock(return_value=2)  # type: ignore[attr-defined]
    battle_mod = ModuleType("battle_engine")
    battle_mod.refund_all_active_battles = AsyncMock(return_value=3)  # type: ignore[attr-defined]

    with (
        patch.dict(sys.modules, {
            "russian_roulette_pvp": rr_mod,
            "dice_duel_engine": dice_mod,
            "ttt_engine": ttt_mod,
            "court_engine": court_mod,
            "bet_engine": bet_mod,
            "battle_engine": battle_mod,
        }),
        patch("common.db_pool.get_pool", AsyncMock(return_value=MagicMock())),
        patch.object(shared_state, "_active_duels", {}),
    ):
        await main.refund_all_pending_escrows()

    court_mod.refund_all_active_court_bets.assert_awaited_once()
    bet_mod.refund_all_active_bets.assert_awaited_once()
    battle_mod.refund_all_active_battles.assert_awaited_once()


@pytest.mark.asyncio
async def test_cb_court_info_idle_and_active():
    """court:info shows launch rules when idle and live anonymous trial card/buttons when active."""
    court_engine._active_trials.clear()
    court_engine._board_active_trial.clear()
    try:
        cb_idle = MagicMock()
        cb_idle.data = "court:info"
        cb_idle.from_user = SimpleNamespace(id=101, is_bot=False)
        cb_idle.answer = AsyncMock()
        cb_idle.message = MagicMock()
        cb_idle.message.answer = AsyncMock()

        await court_engine.cb_court_info(cb_idle, board_id="b")
        cb_idle.answer.assert_awaited_once()
        idle_text = cb_idle.message.answer.call_args.args[0]
        assert "/court" in idle_text and "активного заседания нет" in idle_text

        now = time.time()
        trial = court_engine.CourtTrial(
            trial_id="info1234",
            board_id="b",
            post_num=555,
            defendant_id=987654,
            initiator_id=111222,
            excerpt="спорный тейк",
            created_at=now,
            expires_at=now + 180.0,
            votes={301: "guilty", 302: "innocent"},
            bet_sides={301: "guilty"},
            bet_counts={301: 2},
        )
        court_engine._active_trials[trial.trial_id] = trial
        court_engine._board_active_trial["b"] = trial.trial_id

        cb_live = MagicMock()
        cb_live.data = "court:info"
        cb_live.from_user = SimpleNamespace(id=102, is_bot=False)
        cb_live.answer = AsyncMock()
        cb_live.message = MagicMock()
        cb_live.message.answer = AsyncMock()

        await court_engine.cb_court_info(cb_live, board_id="b")
        live_text = cb_live.message.answer.call_args.args[0]
        live_kb = cb_live.message.answer.call_args.kwargs["reply_markup"]
        assert "#555" in live_text
        assert "500 ₪" in live_text
        assert "987654" not in live_text
        cbs = {btn.callback_data for row in live_kb.inline_keyboard for btn in row}
        assert f"court:vote:{trial.trial_id}:guilty" in cbs
        assert f"court:bet:{trial.trial_id}:innocent" in cbs
    finally:
        court_engine._active_trials.clear()
        court_engine._board_active_trial.clear()
