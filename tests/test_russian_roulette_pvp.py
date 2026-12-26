# -*- coding: utf-8 -*-
"""
test_russian_roulette_pvp.py — Unit & Integration Tests for PvP Russian Roulette
"""

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import aiosqlite
from russian_roulette_pvp import (
    create_rr_challenge,
    accept_rr_challenge,
    pull_rr_trigger,
    surrender_rr_game,
    format_drum_visual,
    get_shot_probability,
    active_rr_games,
    user_active_rr_game,
    rr_watchdog_step,
    MAX_RR_BET
)


class TestRussianRoulettePvP(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        # Reset memory state before each test
        active_rr_games.clear()
        user_active_rr_game.clear()

        # In-memory SQLite DB for testing
        self.db = await aiosqlite.connect(":memory:")
        await self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS Users (
                user_id INTEGER,
                board_id TEXT,
                balance REAL DEFAULT 0,
                active_items TEXT DEFAULT '{}',
                custom_prefix TEXT,
                PRIMARY KEY(user_id, board_id)
            )
            """
        )
        await self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS UserTransactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                amount REAL,
                tx_type TEXT,
                description TEXT,
                timestamp REAL
            )
            """
        )
        await self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS AbuFund (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                total_amount REAL DEFAULT 0
            )
            """
        )
        await self.db.execute("INSERT OR IGNORE INTO AbuFund (id, total_amount) VALUES (1, 0)")
        await self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS GlobalStats (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )
        await self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS Mutes (
                user_id INTEGER,
                board_id TEXT,
                mute_type TEXT,
                expires_at REAL,
                PRIMARY KEY(user_id, board_id, mute_type)
            )
            """
        )
        await self.db.commit()
        import shared_state
        shared_state.board_data.get("b", {}).get("mutes", {}).clear()

        self.pool_patch = patch("common.db_pool.get_pool", return_value=self.db)
        self.mock_pool = self.pool_patch.start()
        self.pool_patch2 = patch("russian_roulette_pvp.get_pool", return_value=self.db)
        self.mock_pool2 = self.pool_patch2.start()

    async def asyncTearDown(self):
        self.pool_patch.stop()
        self.pool_patch2.stop()
        import shared_state
        shared_state.board_data.get("b", {}).get("mutes", {}).clear()
        await self.db.close()

    async def test_drum_math_and_visuals(self):
        """Tests chamber probabilities and visual drum representation."""
        self.assertEqual(get_shot_probability(0), 16.7)
        self.assertEqual(get_shot_probability(1), 20.0)
        self.assertEqual(get_shot_probability(2), 25.0)
        self.assertEqual(get_shot_probability(3), 33.3)
        self.assertEqual(get_shot_probability(4), 50.0)
        self.assertEqual(get_shot_probability(5), 100.0)

        vis_start = format_drum_visual(0)
        self.assertIn("🎯", vis_start)
        self.assertIn("⚪", vis_start)

        vis_mid = format_drum_visual(2)
        self.assertIn("💨", vis_mid)
        self.assertIn("🎯", vis_mid)

        vis_boom = format_drum_visual(3, is_finished=True, outcome="shot")
        self.assertIn("💥", vis_boom)

    async def test_challenge_creation_and_balance_check(self):
        """Tests challenge creation rules and balance validations."""
        p1 = 1001
        # Set p1 balance to 500
        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 500)", (p1,))
        await self.db.commit()

        # Below minimum bet
        ok, msg, gid = await create_rr_challenge("b", p1, bet=10)
        self.assertFalse(ok)
        self.assertIn("Минимальная ставка", msg)

        # Above maximum bet
        ok, msg, gid = await create_rr_challenge("b", p1, bet=MAX_RR_BET + 1)
        self.assertFalse(ok)
        self.assertIn("Максимальная ставка", msg)

        # Exceeds user balance
        ok, msg, gid = await create_rr_challenge("b", p1, bet=1000)
        self.assertFalse(ok)
        self.assertIn("Недостаточно шекелей", msg)

        # Valid challenge
        ok, msg, gid = await create_rr_challenge("b", p1, bet=200)
        self.assertTrue(ok)
        self.assertIsNotNone(gid)
        self.assertIn(p1, user_active_rr_game)

        # Cannot create another game while one is active
        ok2, msg2, _ = await create_rr_challenge("b", p1, bet=200)
        self.assertFalse(ok2)
        self.assertIn("активная партия или вызов", msg2)

    async def test_challenge_acceptance_and_escrow(self):
        """Tests accepting challenge, balance escrow deduction, and starting game."""
        p1 = 1001
        p2 = 1002
        bet = 300

        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 1000)", (p1,))
        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 1000)", (p2,))
        await self.db.commit()

        ok, _, gid = await create_rr_challenge("b", p1, bet=bet)
        self.assertTrue(ok)

        # Self-play prevention
        ok_self, msg_self, _ = await accept_rr_challenge(gid, p1)
        self.assertFalse(ok_self)
        self.assertIn("с самим собой", msg_self)

        # Successful accept
        ok_acc, msg_acc, game = await accept_rr_challenge(gid, p2)
        self.assertTrue(ok_acc)
        self.assertEqual(game["state"], "playing")
        self.assertEqual(game["acceptor_id"], p2)
        self.assertIn(game["turn"], (p1, p2))
        self.assertEqual(game["current_chamber"], 0)

        # Check balances deducted by bet
        async with self.db.execute("SELECT balance FROM Users WHERE user_id=?", (p1,)) as c:
            bal1 = (await c.fetchone())[0]
        async with self.db.execute("SELECT balance FROM Users WHERE user_id=?", (p2,)) as c:
            bal2 = (await c.fetchone())[0]

        self.assertEqual(bal1, 700)
        self.assertEqual(bal2, 700)

    async def test_trigger_pull_survive_and_shot(self):
        """Tests survivor click and death shot on live round."""
        p1 = 2001
        p2 = 2002
        bet = 100

        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 1000)", (p1,))
        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 1000)", (p2,))
        await self.db.commit()

        ok, _, gid = await create_rr_challenge("b", p1, bet=bet)
        ok_acc, _, game = await accept_rr_challenge(gid, p2)
        self.assertTrue(ok_acc)

        # Force bullet chamber to 1 (chamber index 1 is bullet, chamber 0 is empty)
        game["bullet_chamber"] = 1
        turn1 = game["turn"]
        waiting_player = p2 if turn1 == p1 else p1

        # Attempt to shoot out of turn
        ok_wrong, msg_wrong, _ = await pull_rr_trigger(gid, waiting_player)
        self.assertFalse(ok_wrong)
        self.assertIn("не твой ход", msg_wrong)

        # 1st shot: Chamber 0 is EMPTY -> Click!
        ok_shot1, msg_shot1, g_after1 = await pull_rr_trigger(gid, turn1)
        self.assertTrue(ok_shot1)
        self.assertTrue(any(w in msg_shot1.upper() for w in ["ЩЁЛК", "ЩЕЛК", "ОСЕЧКА", "ПУСТО", "БАРАБАН", "ЖИВЕШЬ"]))
        self.assertEqual(g_after1["current_chamber"], 1)
        self.assertEqual(g_after1["turn"], waiting_player)
        self.assertFalse(g_after1["finished"])

        # 2nd shot: Chamber 1 is BULLET -> BOOM!
        ok_shot2, _, g_after2 = await pull_rr_trigger(gid, waiting_player)
        self.assertTrue(ok_shot2)
        self.assertTrue(g_after2["finished"])
        self.assertEqual(g_after2["outcome"], "shot")
        self.assertEqual(g_after2["loser_id"], waiting_player)
        self.assertEqual(g_after2["winner_id"], turn1)

        # Check winner payout (pot = 200, 5% rake = 10, payout = 190, +200 ach_duel_win reward = 1290)
        async with self.db.execute("SELECT balance FROM Users WHERE user_id=?", (turn1,)) as c:
            win_bal = (await c.fetchone())[0]
        self.assertIn(win_bal, (1090.0, 1290.0))

        # Check loser mute in Mutes table (30 minutes = 1800s)
        async with self.db.execute("SELECT expires_at FROM Mutes WHERE user_id=? AND mute_type='mute'", (waiting_player,)) as c:
            mute_row = await c.fetchone()
            self.assertIsNotNone(mute_row)
            self.assertGreater(mute_row[0], time.time() + 500)

    async def test_voluntary_surrender(self):
        """Tests voluntary surrender."""
        p1 = 3001
        p2 = 3002
        bet = 100

        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 500)", (p1,))
        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 500)", (p2,))
        await self.db.commit()

        ok, _, gid = await create_rr_challenge("b", p1, bet=bet)
        await accept_rr_challenge(gid, p2)

        # P2 surrenders
        ok_sur, _, game = await surrender_rr_game(gid, p2)
        self.assertTrue(ok_sur)
        self.assertTrue(game["finished"])
        self.assertEqual(game["outcome"], "surrender")
        self.assertEqual(game["loser_id"], p2)
        self.assertEqual(game["winner_id"], p1)

        # P2 is muted in DB
        async with self.db.execute("SELECT expires_at FROM Mutes WHERE user_id=?", (p2,)) as c:
            mute_row = await c.fetchone()
            self.assertIsNotNone(mute_row)
            self.assertGreater(mute_row[0], time.time() + 500)

    async def test_turn_timeout_watchdog(self):
        """Tests auto-timeout when player does not pull the trigger within 60s."""
        p1 = 4001
        p2 = 4002
        bet = 100

        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 500)", (p1,))
        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 500)", (p2,))
        await self.db.commit()

        ok, _, gid = await create_rr_challenge("b", p1, bet=bet)
        ok_acc, _, game = await accept_rr_challenge(gid, p2)
        self.assertTrue(ok_acc)

        # Fast forward time past deadline
        game["turn_deadline_ts"] = time.time() - 5.0
        turn_player = game["turn"]
        other_player = p2 if turn_player == p1 else p1

        # Run watchdog step
        await rr_watchdog_step()

        self.assertTrue(game["finished"])
        self.assertEqual(game["outcome"], "timeout")
        self.assertEqual(game["loser_id"], turn_player)
        self.assertEqual(game["winner_id"], other_player)

        # Loser received 30m mute in DB
        async with self.db.execute("SELECT expires_at FROM Mutes WHERE user_id=?", (turn_player,)) as c:
            mute_row = await c.fetchone()
            self.assertIsNotNone(mute_row)
            self.assertGreater(mute_row[0], time.time() + 500)

    async def test_rr_drum_spin_guards_tooltip_and_race(self):
        """Tests drum spin tooltip, out-of-turn/expired/finished rejection, and concurrent spin race."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        from aiogram import types
        from russian_roulette_pvp import (
            spin_rr_drum,
            cb_rr_spin,
            format_rr_game_message,
            get_rr_game_keyboard,
        )

        p1 = 5001
        p2 = 5002
        bet = 100
        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 500)", (p1,))
        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 500)", (p2,))
        await self.db.commit()

        ok, _, gid = await create_rr_challenge("b", p1, bet=bet)
        self.assertTrue(ok)
        ok_acc, _, game = await accept_rr_challenge(gid, p2)
        self.assertTrue(ok_acc)

        # At chamber 0, tooltip should NOT appear
        turn_uid = game["turn"]
        other_uid = p2 if turn_uid == p1 else p1
        msg_ch0 = format_rr_game_message(game)
        self.assertNotIn("Есть 1 прокрутка барабана", msg_ch0)

        # Advance chamber to 2 -> tooltip MUST appear for player with unused spin, and keyboard offers 1x spin only on turn
        game["current_chamber"] = 2
        msg_ch2 = format_rr_game_message(game)
        self.assertIn("Есть 1 прокрутка барабана", msg_ch2)
        kb_turn = get_rr_game_keyboard(gid, is_my_turn=True, can_spin=True)
        self.assertTrue(any(btn.callback_data == f"rr_spin:{gid}" for row in kb_turn.inline_keyboard for btn in row))
        kb_wait = get_rr_game_keyboard(gid, is_my_turn=False, can_spin=True)
        self.assertFalse(any(btn.callback_data == f"rr_spin:{gid}" for row in kb_wait.inline_keyboard for btn in row))

        # Out-of-turn user cannot spin
        ok_oot, _, _ = await spin_rr_drum(gid, other_uid)
        self.assertFalse(ok_oot)

        # Expired turn deadline blocks spin without resetting timer or burning spin
        old_deadline = time.time() - 5.0
        game["turn_deadline_ts"] = old_deadline
        ok_exp, exp_msg, _ = await spin_rr_drum(gid, turn_uid)
        self.assertFalse(ok_exp)
        self.assertIn("Время", exp_msg)
        self.assertEqual(game["turn_deadline_ts"], old_deadline)
        self.assertFalse(game.get("spin_used", {}).get(turn_uid, False))

        # Restore active deadline and fire two concurrent cb_rr_spin calls: only 1 can win
        game["turn_deadline_ts"] = time.time() + 60.0
        cb1 = AsyncMock(spec=types.CallbackQuery)
        cb1.from_user = MagicMock(id=turn_uid)
        cb1.data = f"rr_spin:{gid}"
        cb1.answer = AsyncMock()
        cb1.message = AsyncMock(spec=types.Message)
        cb1.message.chat = MagicMock(id=turn_uid)
        cb1.message.message_id = 101
        cb1.bot = AsyncMock()

        cb2 = AsyncMock(spec=types.CallbackQuery)
        cb2.from_user = MagicMock(id=turn_uid)
        cb2.data = f"rr_spin:{gid}"
        cb2.answer = AsyncMock()
        cb2.message = AsyncMock(spec=types.Message)
        cb2.message.chat = MagicMock(id=turn_uid)
        cb2.message.message_id = 102
        cb2.bot = AsyncMock()

        await asyncio.gather(cb_rr_spin(cb1), cb_rr_spin(cb2))

        self.assertEqual(game["current_chamber"], 0)
        self.assertTrue(game["spin_used"].get(turn_uid))
        answers = [
            cb1.answer.call_args.args[0] if cb1.answer.call_args and cb1.answer.call_args.args else "",
            cb2.answer.call_args.args[0] if cb2.answer.call_args and cb2.answer.call_args.args else "",
        ]
        success_cnt = sum(1 for a in answers if "Барабан прокручен" in a)
        reject_cnt = sum(1 for a in answers if ("уже заряжен" in a or "уже крутил" in a))
        self.assertEqual(success_cnt, 1)
        self.assertEqual(reject_cnt, 1)

        # Tooltip disappears after spin is used (even at chamber >= 1)
        game["current_chamber"] = 2
        msg_used = format_rr_game_message(game)
        self.assertNotIn("Есть 1 прокрутка барабана", msg_used)

        # Finished game rejects spin
        game["finished"] = True
        game["state"] = "finished"
        ok_fin, _, _ = await spin_rr_drum(gid, turn_uid)
        self.assertFalse(ok_fin)

    async def test_rr_spin_grace_window_timeout_and_post_create_restrictions(self):
        """
        Tests:
        - Spinning 1ms before timeout grants <=30s grace (not full 120s reset) and cannot repeat.
        - Clicking cb_rr_spin after deadline settles timeout forfeit immediately without burning spin.
        - /rr decline cleans broadcast_msgs; pending challenge refunds & closes on creator mute/isolation/ban.
        """
        from unittest.mock import AsyncMock, MagicMock
        from aiogram import types
        from russian_roulette_pvp import (
            spin_rr_drum,
            cb_rr_spin,
            cmd_russian_roulette,
            format_rr_game_message,
            RR_TURN_TIMEOUT_SEC,
        )

        p1 = 5101
        p2 = 5102
        p3 = 5103
        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 1000)", (p1,))
        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 1000)", (p2,))
        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 1000)", (p3,))
        await self.db.commit()

        # 1. Spin just before deadline (0.5s left) grants grace <= 35s, never +120s
        ok, _, gid1 = await create_rr_challenge("b", p1, bet=100)
        self.assertTrue(ok)
        ok_acc, _, g1 = await accept_rr_challenge(gid1, p2)
        self.assertTrue(ok_acc)
        turn1 = g1["turn"]
        g1["current_chamber"] = 2
        now = time.time()
        g1["turn_deadline_ts"] = now + 0.5
        ok_grace, _, g1 = await spin_rr_drum(gid1, turn1)
        self.assertTrue(ok_grace)
        rem_after = g1["turn_deadline_ts"] - time.time()
        self.assertLessEqual(rem_after, 35.0)
        self.assertLess(rem_after, RR_TURN_TIMEOUT_SEC - 10.0)
        # Second spin rejected and doesn't touch deadline
        saved_dl = g1["turn_deadline_ts"]
        ok_twice, _, _ = await spin_rr_drum(gid1, turn1)
        self.assertFalse(ok_twice)
        self.assertEqual(g1["turn_deadline_ts"], saved_dl)
        # Clean up duel 1 and clear surrender mute (DB + RAM) before duel 2
        await surrender_rr_game(gid1, turn1)
        import shared_state
        await self.db.execute("DELETE FROM Mutes")
        await self.db.commit()
        shared_state.board_data.get("b", {}).get("mutes", {}).clear()

        # 2. Clicking cb_rr_spin after deadline immediately settles timeout forfeit
        ok2, _, gid2 = await create_rr_challenge("b", p1, bet=100)
        self.assertTrue(ok2)
        ok_acc2, _, g2 = await accept_rr_challenge(gid2, p2)
        self.assertTrue(ok_acc2)
        turn2 = g2["turn"]
        other2 = p2 if turn2 == p1 else p1
        g2["current_chamber"] = 1
        g2["turn_deadline_ts"] = time.time() - 1.0
        g2["player_msgs"] = {p1: (p1, 201), p2: (p2, 202)}

        cb_late = AsyncMock(spec=types.CallbackQuery)
        cb_late.from_user = MagicMock(id=turn2)
        cb_late.data = f"rr_spin:{gid2}"
        cb_late.answer = AsyncMock()
        cb_late.message = AsyncMock(spec=types.Message)
        cb_late.message.chat = MagicMock(id=turn2)
        cb_late.message.message_id = 201
        cb_late.bot = AsyncMock()
        cb_late.bot.edit_message_text = AsyncMock()
        cb_late.bot.send_message = AsyncMock()

        with patch("russian_roulette_pvp.broadcast_game_announcement", AsyncMock()):
            await cb_rr_spin(cb_late)
        self.assertTrue(g2["finished"])
        self.assertEqual(g2["outcome"], "timeout")
        self.assertEqual(g2["winner_id"], other2)
        self.assertFalse(g2.get("spin_used", {}).get(turn2, False))
        # No raw user_id leaked in formatted finished card
        fin_txt = format_rr_game_message(g2)
        self.assertNotIn(str(p1), fin_txt)
        self.assertNotIn(str(p2), fin_txt)

        # 3. Pending escrowed challenge muted mid-wait gets refunded & broadcast cleared by watchdog
        await self.db.execute("DELETE FROM Mutes")
        await self.db.commit()
        shared_state.board_data.get("b", {}).get("mutes", {}).clear()
        ok3, _, gid3 = await create_rr_challenge("b", p3, bet=200)
        self.assertTrue(ok3)
        g3 = active_rr_games[gid3]
        g3["escrowed"] = True
        g3["broadcast_msgs"] = [(p1, 301)]
        await self.db.execute("UPDATE Users SET balance = balance - 200 WHERE user_id = ?", (p3,))
        await self.db.execute(
            "INSERT INTO Mutes (user_id, board_id, mute_type, expires_at) VALUES (?, 'b', 'mute', ?)",
            (p3, time.time() + 1200),
        )
        await self.db.commit()

        wd_bot = AsyncMock()
        wd_bot.edit_message_text = AsyncMock()
        wd_bot.send_message = AsyncMock()
        await rr_watchdog_step(bot=wd_bot)
        self.assertTrue(g3["finished"])
        self.assertEqual(g3["state"], "cancelled")
        async with self.db.execute("SELECT balance FROM Users WHERE user_id = ?", (p3,)) as c:
            self.assertEqual((await c.fetchone())[0], 1000.0)
        wd_bot.edit_message_text.assert_awaited()

        # 4. /rr decline clears broadcast_msgs
        await self.db.execute("DELETE FROM Mutes")
        await self.db.commit()
        ok4, _, gid4 = await create_rr_challenge("b", p3, bet=100)
        self.assertTrue(ok4)
        active_rr_games[gid4]["broadcast_msgs"] = [(p1, 401), (p2, 402)]
        dec_msg = MagicMock(spec=types.Message)
        dec_msg.from_user = MagicMock(id=p3)
        dec_msg.chat = MagicMock(id=p3)
        dec_msg.text = "/rr decline"
        dec_msg.answer = AsyncMock()
        dec_msg.bot = AsyncMock()
        dec_msg.bot.edit_message_text = AsyncMock()
        await cmd_russian_roulette(dec_msg, board_id="b")
        self.assertNotIn(gid4, active_rr_games)
        self.assertEqual(dec_msg.bot.edit_message_text.await_count, 2)

    async def test_rr_lobby_menu_owner_blocks_group_strangers(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock
        from aiogram import types
        from common.bot_helpers import _MENU_MESSAGE_OWNERS
        from russian_roulette_pvp import cb_rr_create, cb_rr_lobby, cmd_russian_roulette

        owner_id, stranger_id = 1001, 2002
        group_chat_id, msg_id = -1009933, 7701
        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 1000)", (owner_id,))
        await self.db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 1000)", (stranger_id,))
        await self.db.commit()

        cmd_msg = MagicMock(spec=types.Message)
        cmd_msg.from_user = MagicMock(id=owner_id)
        cmd_msg.chat = SimpleNamespace(id=group_chat_id, type="supergroup")
        cmd_msg.text = "/rr"
        cmd_msg.reply_to_message = None
        cmd_msg.bot = AsyncMock()
        sent_lobby = MagicMock(spec=types.Message)
        sent_lobby.chat = SimpleNamespace(id=group_chat_id, type="supergroup")
        sent_lobby.message_id = msg_id

        try:
            with patch("banner_manager.send_banner_message", AsyncMock(return_value=sent_lobby)):
                await cmd_russian_roulette(cmd_msg, board_id="b")

            self.assertEqual(_MENU_MESSAGE_OWNERS.get((group_chat_id, msg_id)), owner_id)

            def _mk_cb(uid, data_str):
                cb = MagicMock(spec=types.CallbackQuery)
                cb.from_user = MagicMock(id=uid)
                cb.data = data_str
                cb.bot = AsyncMock()
                cb.answer = AsyncMock()
                cb.message = MagicMock(spec=types.Message)
                cb.message.chat = SimpleNamespace(id=group_chat_id, type="supergroup")
                cb.message.message_id = msg_id
                cb.message.reply_to_message = None
                cb.message.reply_markup = None
                cb.message.edit_caption = AsyncMock(return_value=True)
                cb.message.edit_text = AsyncMock(return_value=True)
                return cb

            with patch("russian_roulette_pvp.spawn_task", side_effect=lambda c, name=None: c.close() or None):
                st_lobby = _mk_cb(stranger_id, "rr:lobby:500:0")
                await cb_rr_lobby(st_lobby, board_id="b")
                st_lobby.answer.assert_called_once()
                self.assertTrue(st_lobby.answer.call_args.kwargs.get("show_alert"))
                st_lobby.message.edit_caption.assert_not_called()

                st_create = _mk_cb(stranger_id, "rr:create:100:0")
                await cb_rr_create(st_create, board_id="b")
                st_create.answer.assert_called_once()
                self.assertTrue(st_create.answer.call_args.kwargs.get("show_alert"))
                self.assertEqual(len(active_rr_games), 0)

                own_lobby = _mk_cb(owner_id, "rr:lobby:500:0")
                await cb_rr_lobby(own_lobby, board_id="b")
                own_lobby.message.edit_caption.assert_called_once()

                own_create = _mk_cb(owner_id, "rr:create:100:0")
                await cb_rr_create(own_create, board_id="b")
                self.assertIn(owner_id, user_active_rr_game)
        finally:
            gid = user_active_rr_game.pop(owner_id, None)
            if gid:
                active_rr_games.pop(gid, None)
            _MENU_MESSAGE_OWNERS.pop((group_chat_id, msg_id), None)


if __name__ == "__main__":
    unittest.main()
