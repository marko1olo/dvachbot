# -*- coding: utf-8 -*-
"""Wave 15 targeted regression tests for main.py Batch 2 fixes."""
from __future__ import annotations

import asyncio
import datetime as real_dt
import json
import time
from datetime import timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.filters import Command

import casino_engine
import common.config as common_config
import main


def _make_msg(
    user_id: int,
    text: str = "",
    *,
    with_reply: bool = False,
    chat_id: int | None = None,
    chat_type: str = "private",
) -> MagicMock:
    m = MagicMock()
    m.from_user = SimpleNamespace(id=user_id, is_bot=False, username="tester", first_name="Test")
    m.chat = SimpleNamespace(id=chat_id if chat_id is not None else user_id, type=chat_type)
    m.message_id = 1001
    m.text = text
    m.caption = None
    m.answer = AsyncMock()
    m.answer_photo = AsyncMock()
    m.reply = AsyncMock()
    m.delete = AsyncMock()
    m.bot = MagicMock()
    m.bot.id = 999999
    m.bot.get_me = AsyncMock(return_value=SimpleNamespace(username="dvach_test_bot"))
    m.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=555))
    if with_reply:
        m.reply_to_message = MagicMock()
        m.reply_to_message.chat = SimpleNamespace(id=777001)
        m.reply_to_message.message_id = 4242
        m.reply_to_message.from_user = SimpleNamespace(id=999999, is_bot=True)
    else:
        m.reply_to_message = None
    return m


async def _seed_user(
    db,
    uid: int,
    board_id: str = "b",
    balance: float = 5000.0,
    posts_count: int = 50,
    active_items: dict | None = None,
    is_isolated: int = 0,
):
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)", (board_id, f"/{board_id}/"))
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items, is_isolated, status, cursed_until) "
        "VALUES (?, ?, ?, ?, ?, ?, 'active', 0)",
        (uid, board_id, balance, posts_count, json.dumps(active_items or {}), is_isolated),
    )
    await db.commit()


async def _get_items(db, uid: int, board_id: str = "b") -> dict:
    async with db.execute(
        "SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?",
        (uid, board_id),
    ) as cur:
        row = await cur.fetchone()
    return json.loads(row[0]) if row and row[0] else {}


class _DummyLock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


# =============================================================================
# 1. cmd_flag_ua & cmd_flag_ru: mute, shadow-mute, newbie <15, reflect_shield
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler_name,gun_key,flag_key",
    [
        ("cmd_flag_ua", "flag_ua_gun", "flag_ua_until"),
        ("cmd_flag_ru", "flag_ru_gun", "flag_ru_until"),
    ],
)
async def test_flags_block_muted_shadow_muted_newbie_and_bounce_shield(
    isolated_test_db, handler_name, gun_key, flag_key
):
    db = isolated_test_db
    attacker, victim = 61001, 61002
    handler = getattr(main, handler_name)
    now = int(time.time())

    # 1a. Muted attacker blocked before consuming gun
    await _seed_user(db, attacker, "b", active_items={gun_key: True})
    await _seed_user(db, victim, "b", posts_count=50, active_items={})
    msg = _make_msg(attacker, "/flag", with_reply=True)
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=True)),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=victim)),
    ):
        await handler(msg, board_id="b")
    assert "муте" in msg.answer.call_args.args[0]
    assert (await _get_items(db, attacker))[gun_key] is True

    # 1b. Shadow-muted attacker gets fake miss, victim untouched, gun untouched
    msg2 = _make_msg(attacker, "/flag", with_reply=True)
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=True)),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=victim)),
    ):
        await handler(msg2, board_id="b")
    assert "Флаг унесло ветром" in msg2.answer.call_args.args[0]
    assert (await _get_items(db, attacker))[gun_key] is True
    assert not (await _get_items(db, victim)).get(flag_key)

    # 1c. Newbie (<15 posts) protected, gun preserved
    await _seed_user(db, victim, "b", posts_count=10, active_items={})
    msg3 = _make_msg(attacker, "/flag", with_reply=True)
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=False)),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=victim)),
        patch.object(main, "check_isolation_combat_guard", AsyncMock(return_value=False)),
    ):
        await handler(msg3, board_id="b")
    assert "ИММУНИТЕТ НОВИЧКА" in msg3.answer.call_args.args[0]
    assert (await _get_items(db, attacker))[gun_key] is True

    # 1d. reflect_shield bounces flag back to attacker, breaks shield, syncs cross-board
    await _seed_user(db, attacker, "b", active_items={gun_key: True})
    await _seed_user(db, attacker, "sex", active_items={gun_key: True})
    await _seed_user(
        db,
        victim,
        "b",
        posts_count=50,
        active_items={"reflect_shield_until": now + 1800, "shield_until": now + 1800, "shield": True},
    )
    await _seed_user(
        db,
        victim,
        "sex",
        posts_count=50,
        active_items={"reflect_shield_until": now + 1800, "shield_until": now + 1800, "shield": True},
    )
    msg4 = _make_msg(attacker, "/flag", with_reply=True)
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=False)),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=victim)),
        patch.object(main, "check_isolation_combat_guard", AsyncMock(return_value=False)),
    ):
        await handler(msg4, board_id="b")
    assert "РИКОШЕТ ЗЕРКАЛА" in msg4.answer.call_args.args[0]
    att_b = await _get_items(db, attacker, "b")
    att_sex = await _get_items(db, attacker, "sex")
    vic_b = await _get_items(db, victim, "b")
    vic_sex = await _get_items(db, victim, "sex")
    assert att_b[gun_key] is False and att_sex[gun_key] is False
    assert att_b[flag_key] > now and att_sex[flag_key] > now
    assert vic_b["reflect_shield_until"] == 0 and vic_sex["reflect_shield_until"] == 0
    assert vic_b["shield"] is False and vic_sex["shield"] is False


# =============================================================================
# 2. cmd_extinguish: isolation guard + Scenario B mute/shadow-mute/debuffs
# =============================================================================


@pytest.mark.asyncio
async def test_extinguish_isolation_and_scenario_b_guards(isolated_test_db):
    db = isolated_test_db
    attacker, victim = 62001, 62002
    now = int(time.time())
    await _seed_user(db, attacker, "b", active_items={"extinguisher_obep": True, "extinguisher_obep_charges": 2})
    await _seed_user(db, victim, "b", posts_count=50, active_items={})

    # 2a. Isolation blocks Scenario A rescue too
    msg_iso = _make_msg(attacker, "/extinguish", with_reply=True)
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "db_lock", _DummyLock()),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=victim)),
        patch.object(main, "check_isolation_combat_guard", AsyncMock(return_value=True)) as mock_iso,
    ):
        await main.cmd_extinguish(msg_iso, board_id="b")
    mock_iso.assert_awaited_once()
    assert (await _get_items(db, attacker))["extinguisher_obep_charges"] == 2

    # 2b. Scenario B blocks muted attacker
    msg_mute = _make_msg(attacker, "/extinguish", with_reply=True)
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "db_lock", _DummyLock()),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=victim)),
        patch.object(main, "check_isolation_combat_guard", AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=True)),
    ):
        await main.cmd_extinguish(msg_mute, board_id="b")
    assert "муте" in msg_mute.answer.call_args.args[0]
    assert (await _get_items(db, attacker))["extinguisher_obep_charges"] == 2

    # 2c. Scenario B blocks shadow-muted attacker with fake miss
    msg_sm = _make_msg(attacker, "/extinguish", with_reply=True)
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "db_lock", _DummyLock()),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=victim)),
        patch.object(main, "check_isolation_combat_guard", AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=True)),
    ):
        await main.cmd_extinguish(msg_sm, board_id="b")
    assert "Пшик" in msg_sm.answer.call_args.args[0]
    assert (await _get_items(db, attacker))["extinguisher_obep_charges"] == 2

    # 2d. Scenario B blocks foamed attacker, while self-clean still works
    await _seed_user(
        db,
        attacker,
        "b",
        active_items={"extinguisher_obep": True, "extinguisher_obep_charges": 2, "foamed_until": now + 300},
    )
    msg_foam = _make_msg(attacker, "/extinguish", with_reply=True)
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "db_lock", _DummyLock()),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=victim)),
        patch.object(main, "check_isolation_combat_guard", AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=False)),
    ):
        await main.cmd_extinguish(msg_foam, board_id="b")
    assert (await _get_items(db, attacker))["extinguisher_obep_charges"] == 2
    assert (await _get_items(db, victim)).get("foamed_until") is None

    msg_self = _make_msg(attacker, "/extinguish", with_reply=False)
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "db_lock", _DummyLock()),
        patch.object(main, "log_global_event", AsyncMock()),
    ):
        await main.cmd_extinguish(msg_self, board_id="b")
    assert "САМООЧИЩЕНИЕ" in msg_self.reply.call_args.args[0]
    assert (await _get_items(db, attacker))["extinguisher_obep_charges"] == 1


# =============================================================================
# 3. cmd_curse & cmd_schizopill: stack over debuffs + respect tinfoil_until
# =============================================================================


@pytest.mark.asyncio
async def test_curse_and_schizopill_stack_and_honor_tinfoil_until(isolated_test_db):
    db = isolated_test_db
    attacker, victim = 63001, 63002
    now = int(time.time())
    main._NONLETHAL_CD.clear() if hasattr(main, "_NONLETHAL_CD") else None

    # 3a. Target neutralized by shit_until -> curse STILL applies
    await _seed_user(db, attacker, "b", active_items={"laxative_gun": True, "schizopill_gun": True})
    await _seed_user(db, victim, "b", posts_count=50, active_items={"shit_until": now + 1800})
    msg_curse = _make_msg(attacker, "/curse", with_reply=True)
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "db_lock", _DummyLock()),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=victim)),
        patch.object(main, "check_isolation_combat_guard", AsyncMock(return_value=False)),
        patch.object(main, "handle_attack_abuse_check", AsyncMock(return_value=False)),
        patch.object(main, "log_global_event", AsyncMock()),
        patch.object(main, "_check_nonlethal_cooldown", return_value=0),
        patch.object(main, "_record_nonlethal_cooldown"),
    ):
        await main.cmd_curse(msg_curse, board_id="b")
    assert (await _get_items(db, victim)).get("cursed_until", 0) > now
    assert (await _get_items(db, attacker)).get("laxative_gun") is False

    # 3b. Target neutralized by shit_until -> schizopill STILL applies
    msg_schizo = _make_msg(attacker, "/schizopill", with_reply=True)
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "db_lock", _DummyLock()),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=victim)),
        patch.object(main, "check_isolation_combat_guard", AsyncMock(return_value=False)),
        patch.object(main, "handle_attack_abuse_check", AsyncMock(return_value=False)),
        patch.object(main, "_check_nonlethal_cooldown", return_value=0),
        patch.object(main, "_record_nonlethal_cooldown"),
    ):
        await main.cmd_schizopill(msg_schizo, board_id="b")
    assert (await _get_items(db, victim)).get("schizo_pill_until", 0) > now
    assert (await _get_items(db, attacker)).get("schizopill_gun") is False

    # 3c. Target protected ONLY by tinfoil_until blocks both curse and schizopill
    await _seed_user(db, attacker, "b", active_items={"laxative_gun": True, "schizopill_gun": True})
    await _seed_user(db, victim, "b", posts_count=50, active_items={"tinfoil_until": now + 18000})
    msg_cf = _make_msg(attacker, "/curse", with_reply=True)
    msg_sf = _make_msg(attacker, "/schizopill", with_reply=True)
    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(main, "db_lock", _DummyLock()),
        patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=victim)),
        patch.object(main, "check_isolation_combat_guard", AsyncMock(return_value=False)),
        patch.object(main, "handle_attack_abuse_check", AsyncMock(return_value=False)),
        patch.object(main, "log_global_event", AsyncMock()),
        patch.object(main, "_check_nonlethal_cooldown", return_value=0),
        patch.object(main, "_record_nonlethal_cooldown"),
        patch("main.random.random", return_value=0.99),
    ):
        await main.cmd_curse(msg_cf, board_id="b")
        await main.cmd_schizopill(msg_sf, board_id="b")
    assert "ШАПОЧКА ИЗ ФОЛЬГИ" in msg_cf.answer.call_args.args[0]
    assert "ШАПОЧКА ИЗ ФОЛЬГИ" in msg_sf.answer.call_args.args[0]


# =============================================================================
# 4. Slots 777: active_bet VIP rake, calculate_jackpot_tax, cross-board sync
# =============================================================================


@pytest.mark.asyncio
async def test_slots_uses_active_bet_jackpot_tax_and_cross_board_sync(isolated_test_db):
    db = isolated_test_db
    uid = 64001
    bet = 10000
    await _seed_user(db, uid, "b", balance=50000.0, active_items={})
    await _seed_user(db, uid, "sex", balance=0.0, active_items={})
    bot = MagicMock()
    bot.send_message = AsyncMock()
    fake_msg = MagicMock()
    fake_msg.answer = AsyncMock()

    with (
        patch.object(main, "get_pool", AsyncMock(return_value=db)),
        patch.object(casino_engine, "is_casino_in_flight", return_value=False),
        patch.object(casino_engine, "clamp_bet_to_limits", side_effect=lambda b, _bal: b),
        patch.object(casino_engine, "calculate_vip_table_rake", return_value=(1000, 9000)),
        patch.object(casino_engine, "is_burn_vip_rake", return_value=True),
        patch.object(casino_engine, "roll_slots", return_value=(("7", "7", "7"), 15.0, "JACKPOT")),
        patch.object(casino_engine, "calculate_jackpot_tax", return_value=(12600, 113400, "")) as mock_tax,
        patch.object(main.lootbox_engine, "roll_trash_lootbox", return_value=("common", "Банка", "desc", {"tinfoil_hat": 9999999999}, 0)),
        patch.object(main.lootbox_engine, "apply_lootbox_reward", return_value=({"shield": True}, 0, "")),
        patch.object(main, "sync_cross_board_combat_state", AsyncMock()) as mock_sync,
        patch.object(main, "add_to_abu_fund", AsyncMock()),
        patch.object(main, "record_user_transaction", AsyncMock()),
        patch.object(main, "spawn_task"),
        patch("banner_manager.send_banner_message", AsyncMock()) as mock_banner,
    ):
        await main._execute_slots_spin(bot, uid, uid, "b", bet, message_to_edit=None)

    # active_bet=9000 * mult=15.0 = 135000, net_change = 126000
    mock_tax.assert_called_once_with(126000, multiplier=15.0)
    mock_sync.assert_awaited_once()
    caption = mock_banner.call_args.kwargs["caption"]
    assert "+135000 ₪" in caption
    assert "Сжигаемый VIP-рейк (10%)" in caption


# =============================================================================
# 5. /ref registered & /start deep links bet/court/stats_hub
# =============================================================================


@pytest.mark.asyncio
async def test_ref_command_registered_and_start_deep_links():
    ref_found = False
    for h in main.dp.message.handlers:
        for flt in h.filters or ():
            if isinstance(flt.callback, Command) and "ref" in flt.callback.commands:
                ref_found = True
    assert ref_found, "/ref command handler must be registered on main.dp"

    msg_ref = _make_msg(65001, "/ref")
    with patch("common.referral_engine.handle_referral_command", AsyncMock()) as mock_ref:
        await main.cmd_ref(msg_ref, board_id="b", stream="ru")
    mock_ref.assert_awaited_once_with(msg_ref, board_id="b", stream="ru")

    for payload, mod_target in (
        ("bet", "bet_engine.cmd_bet"),
        ("court", "court_engine.cmd_court"),
        ("stats_hub", "stats_hub_router.cmd_stats_hub"),
    ):
        msg = _make_msg(65001, f"/start {payload}")
        with patch(mod_target, AsyncMock()) as mock_dest:
            await main.cmd_start(msg, state=MagicMock(), board_id="b", stream="ru")
        mock_dest.assert_awaited_once_with(msg, board_id="b", stream="ru")


# =============================================================================
# 6. SITE_ONLINE=False gates dead tgach.top URLs + cmd_token EN/JP HTML bold
# =============================================================================


@pytest.mark.asyncio
async def test_site_offline_gates_dead_links_and_fixes_token_markdown():
    with patch.object(common_config, "SITE_ONLINE", False):
        # 18hub RU/EN/JP omit tgach.top/h/
        for lang in ("ru", "en", "jp"):
            txt, _kb = main.build_18hub_menu("b", lang=lang)
            assert "tgach.top" not in txt

        # cmd_app returns maintenance notice with no WebApp button
        msg_app = _make_msg(66001, "/app")
        await main.cmd_app(msg_app, board_id="b", stream="ru")
        assert "техобслуживании" in msg_app.answer.call_args.args[0]
        assert msg_app.answer.call_args.kwargs.get("reply_markup") is None

        # cmd_token EN/JP use HTML <b> (no Markdown **) + maintenance note
        with patch.object(main, "ENABLE_MULTILANG", True):
            for lang in ("en", "jp"):
                msg_tok = _make_msg(66001, "/token", chat_type="private")
                with patch.object(main, "get_or_create_api_token", AsyncMock(return_value="TOK123")):
                    await main.cmd_token(msg_tok, board_id="b", stream=lang)
                tok_txt = msg_tok.answer.call_args_list[0].args[0]
                assert "**" not in tok_txt
                assert "<b>" in tok_txt
                assert "maintenance" in tok_txt or "メンテナンス" in tok_txt

        # cmd_invite omits site URL button
        msg_inv = _make_msg(66001, "/invite")
        with patch.object(
            main,
            "_build_invite_referral_context",
            AsyncMock(return_value=("https://t.me/b?start=ref_1", "https://t.me/share/url?url=x", "ref", "Share")),
        ):
            await main.cmd_invite(msg_inv, board_id="b", stream="ru")
        urls = [
            b.url
            for row in msg_inv.answer.call_args.kwargs["reply_markup"].inline_keyboard
            for b in row
            if b.url
        ]
        assert not any("tgach.top" in u for u in urls)


# =============================================================================
# 7. periodic_shop_broadcast shifted to 14:00 UTC + setup_bot_commands text
# =============================================================================


@pytest.mark.asyncio
async def test_shop_broadcast_14_utc_and_command_descriptions():
    class _FixedDt(real_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return real_dt.datetime(2027, 1, 2, 12, 0, 0, tzinfo=tz or timezone.utc)

    sleeps: list[float] = []

    async def _fake_sleep(sec):
        sleeps.append(sec)
        raise asyncio.CancelledError

    with (
        patch("datetime.datetime", _FixedDt),
        patch("random.randint", return_value=0),
        patch("asyncio.sleep", side_effect=_fake_sleep),
    ):
        with pytest.raises(asyncio.CancelledError):
            await main.periodic_shop_broadcast()

    assert sleeps == [7200.0]
    assert "14:00 UTC" in (main.periodic_shop_broadcast.__doc__ or "")
    assert "17:00 MSK" in (main.periodic_shop_broadcast.__doc__ or "")

    mock_bot = MagicMock()
    mock_bot.id = 123
    mock_bot.set_my_commands = AsyncMock(return_value=True)
    mock_bot.get_me = AsyncMock(return_value=SimpleNamespace(username="dvach_test_bot"))
    with patch.object(main, "ADMIN_IDS", [1]):
        await main.setup_bot_commands({"b": mock_bot})
    cmds = mock_bot.set_my_commands.call_args_list[0].args[0]
    desc_map = {c.command: c.description for c in cmds}
    assert len(cmds) == 100 and len(desc_map) == 100
    assert desc_map["stats_hub"] == "📊 Пульс статистики и Wrapped"
    assert desc_map["airdrop"] == "🪂 Ежедневный и недельный дроп"
