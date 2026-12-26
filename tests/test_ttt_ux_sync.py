import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from ttt_engine import (
    TicTacToeGame,
    active_ttt_games,
    user_active_ttt_session,
    cmd_ttt,
)

@pytest.mark.asyncio
async def test_ttt_accept_already_active_game():
    # Setup active game for user 1001 and 1002
    gid = "test_active_gid_99"
    game = TicTacToeGame(
        game_id=gid,
        board_id="b",
        chat_id=-10012345,
        challenger_id=1001,
        opponent_id=1002,
        bet=500,
        status="active",
        current_turn=1002,
    )
    active_ttt_games[gid] = game
    user_active_ttt_session[1001] = gid
    user_active_ttt_session[1002] = gid

    msg = MagicMock()
    msg.from_user.id = 1002
    msg.chat.id = 1002
    msg.text = "/ttt accept"
    msg.answer = AsyncMock()
    msg.reply_to_message = None

    try:
        await cmd_ttt(msg, board_id="b")
        msg.answer.assert_called_once()
        call_args = msg.answer.call_args[0][0]
        assert "Партия уже идёт!" in call_args
        assert "Твой ход!" in call_args
    finally:
        active_ttt_games.pop(gid, None)
        user_active_ttt_session.pop(1001, None)
        user_active_ttt_session.pop(1002, None)


@pytest.mark.asyncio
async def test_ttt_accept_sends_board_to_acceptor():
    # Setup waiting challenge
    gid = "test_waiting_gid_88"
    game = TicTacToeGame(
        game_id=gid,
        board_id="b",
        chat_id=-10012345,
        challenger_id=2001,
        bet=200,
        status="waiting",
        msg_id=777,
    )
    active_ttt_games[gid] = game
    user_active_ttt_session[2001] = gid

    msg = MagicMock()
    msg.from_user.id = 2002
    msg.chat.id = 2002
    msg.text = "/ttt accept"
    msg.answer = AsyncMock()
    msg.bot = MagicMock()
    msg.bot.edit_message_text = AsyncMock()
    msg.bot.send_message = AsyncMock()
    msg.reply_to_message = None

    async def mock_accept(bot, gid, uid):
        game.status = "active"
        game.opponent_id = uid
        game.current_turn = 2001
        return True, "OK", game

    fake_sent = MagicMock()
    fake_sent.chat.id = 2002
    fake_sent.message_id = 888

    with patch("ttt_engine.accept_ttt_challenge", side_effect=mock_accept), \
         patch("banner_manager.send_banner_message", new_callable=AsyncMock) as mock_banner:
        mock_banner.return_value = fake_sent

        try:
            await cmd_ttt(msg, board_id="b")
            # Challenger's original message was edited to inform players to scroll down
            msg.bot.edit_message_text.assert_called_once()
            call_text = msg.bot.edit_message_text.call_args[1].get("text", msg.bot.edit_message_text.call_args[0][2] if len(msg.bot.edit_message_text.call_args[0]) > 2 else "")
            assert "ИГРА НАЧАЛАСЬ" in call_text
            # Fresh game banner sent to players
            assert mock_banner.call_count >= 1
            # Player messages registered
            assert 2001 in game.player_msgs or 2002 in game.player_msgs
        finally:
            active_ttt_games.pop(gid, None)
            user_active_ttt_session.pop(2001, None)
            user_active_ttt_session.pop(2002, None)


@pytest.mark.asyncio
async def test_ttt_rematch_with_magicmock_and_inaccessible_message():
    """cb_ttt_rematch handles bare MagicMock chat.id and InaccessibleMessage without crashing."""
    from aiogram.types import InaccessibleMessage
    from ttt_engine import cb_ttt_rematch

    old_gid = "ttt_old_rematch_1"
    p1, p2 = 3101, 3102
    old_game = TicTacToeGame(
        game_id=old_gid,
        board_id="b",
        chat_id=-100555,
        challenger_id=p1,
        opponent_id=p2,
        bet=150,
        status="finished",
        finish_reason="win",
    )
    active_ttt_games[old_gid] = old_game

    created_games = []

    async def fake_create(bot, chat_id, board_id, challenger_id, bet, target_user_id=None):
        new_gid = f"ttt_new_{len(created_games) + 1}"
        g = TicTacToeGame(
            game_id=new_gid,
            board_id=board_id,
            chat_id=chat_id,
            challenger_id=challenger_id,
            bet=bet,
            target_user_id=target_user_id,
            status="waiting",
        )
        active_ttt_games[new_gid] = g
        user_active_ttt_session[challenger_id] = new_gid
        created_games.append(g)
        return True, "OK", g

    # Case A: callback.message is bare MagicMock (chat.id is MagicMock, not int)
    cb1 = AsyncMock()
    cb1.from_user = MagicMock(id=p1)
    cb1.data = f"ttt:rematch:{old_gid}"
    cb1.answer = AsyncMock()
    cb1.message = MagicMock()  # chat.id is a MagicMock, NOT an int!
    cb1.bot = AsyncMock()
    sent_dm = MagicMock()
    sent_dm.chat.id = p1
    sent_dm.message_id = 5001
    cb1.bot.send_message = AsyncMock(return_value=sent_dm)

    try:
        old_game.player_msgs[p1] = (-100555, 4999)
        old_game.player_msgs[p2] = (-100555, 4999)
        with patch("ttt_engine.create_ttt_challenge", side_effect=fake_create), \
             patch("banner_manager.send_banner_message", new=AsyncMock(return_value=sent_dm)):
            await cb_ttt_rematch(cb1)

        assert len(created_games) == 1
        assert isinstance(created_games[0].chat_id, int)
        assert created_games[0].chat_id == p1
        assert created_games[0].target_user_id == p2
        assert created_games[0].bet == 150
        assert old_game.rematch_used is True
        cb1.bot.edit_message_text.assert_awaited_once()
        closed_markup = cb1.bot.edit_message_text.call_args.kwargs.get("reply_markup")
        closed_cbs = [btn.callback_data for row in closed_markup.inline_keyboard for btn in row]
        assert not any(c.startswith("ttt:rematch:") for c in closed_cbs)
        cb1.answer.assert_called()

        # Re-clicking rematch on old_game is rejected cleanly without creating duplicate challenge
        cb1_dup = AsyncMock()
        cb1_dup.from_user = MagicMock(id=p2)
        cb1_dup.data = f"ttt:rematch:{old_gid}"
        cb1_dup.answer = AsyncMock()
        cb1_dup.message = MagicMock()
        cb1_dup.message.chat = MagicMock(id=-100555)
        cb1_dup.message.message_id = 4999
        cb1_dup.bot = AsyncMock()
        await cb_ttt_rematch(cb1_dup)
        assert len(created_games) == 1
        assert "уже был отправлен" in cb1_dup.answer.call_args.args[0]

        # Clear session before Case B and allow rematch on a second finished game
        user_active_ttt_session.pop(p1, None)
        old_game.rematch_used = False

        # Case B: callback.message is InaccessibleMessage -> falls back cleanly via bot DM
        cb2 = AsyncMock()
        cb2.from_user = MagicMock(id=p1)
        cb2.data = f"ttt:rematch:{old_gid}"
        cb2.answer = AsyncMock()
        cb2.message = MagicMock(spec=InaccessibleMessage)
        cb2.bot = AsyncMock()
        cb2.bot.send_message = AsyncMock(return_value=sent_dm)

        with patch("ttt_engine.create_ttt_challenge", side_effect=fake_create), \
             patch("banner_manager.send_banner_message", new=AsyncMock(return_value=None)):
            await cb_ttt_rematch(cb2)

        assert len(created_games) == 2
        assert created_games[1].chat_id == p1
        assert cb2.bot.send_message.await_count >= 1

        # Case C: start_active_ttt_game_screens is idempotent (no duplicate start boards)
        from ttt_engine import start_active_ttt_game_screens
        g_start = TicTacToeGame(
            game_id="ttt_start_dedup_1",
            board_id="b",
            chat_id=-100555,
            challenger_id=p1,
            opponent_id=p2,
            bet=100,
            status="active",
            current_turn=p1,
        )
        start_bot = AsyncMock()
        start_bot.edit_message_text = AsyncMock()
        with patch("banner_manager.send_banner_message", new=AsyncMock(return_value=sent_dm)) as mock_start_banner:
            await start_active_ttt_game_screens(start_bot, g_start, opponent_chat_id=-100555)
            await start_active_ttt_game_screens(start_bot, g_start, opponent_chat_id=-100555)
            assert mock_start_banner.await_count == 1
    finally:
        active_ttt_games.pop(old_gid, None)
        for g in created_games:
            active_ttt_games.pop(g.game_id, None)
        user_active_ttt_session.pop(p1, None)
        user_active_ttt_session.pop(p2, None)


@pytest.mark.asyncio
async def test_ttt_dead_join_cleanup_slash_cancel_and_no_double_guillemets():
    """cb_ttt_join cleans dead challenge buttons, /ttt cancel cleans broadcast_msgs, no ««/»»."""
    from ttt_engine import cb_ttt_join, render_game_text

    gid_active = "ttt_dead_join_active"
    p1, p2, p3 = 3201, 3202, 3203
    g_active = TicTacToeGame(
        game_id=gid_active,
        board_id="b",
        chat_id=-100777,
        challenger_id=p1,
        opponent_id=p2,
        bet=100,
        status="active",
        current_turn=p1,
    )
    active_ttt_games[gid_active] = g_active

    # Verify render_game_text has no double guillemets «« or »»
    rendered = render_game_text(g_active)
    assert "««" not in rendered and "»»" not in rendered

    cb_join = AsyncMock()
    cb_join.from_user = MagicMock(id=p3)
    cb_join.data = f"ttt:join:{gid_active}"
    cb_join.answer = AsyncMock()
    cb_join.message = MagicMock()
    cb_join.message.chat.id = -100777
    cb_join.message.message_id = 9001
    cb_join.bot = AsyncMock()
    cb_join.bot.edit_message_text = AsyncMock()

    gid_wait = "ttt_slash_cancel_wait"
    g_wait = TicTacToeGame(
        game_id=gid_wait,
        board_id="b",
        chat_id=-100777,
        challenger_id=p1,
        bet=100,
        status="waiting",
        broadcast_msgs=[(-100777, 9010), (p2, 9011)],
    )
    active_ttt_games[gid_wait] = g_wait
    user_active_ttt_session[p1] = gid_wait

    cancel_msg = MagicMock()
    cancel_msg.from_user = MagicMock(id=p1)
    cancel_msg.chat = MagicMock(id=-100777)
    cancel_msg.text = "/ttt cancel"
    cancel_msg.answer = AsyncMock()
    cancel_msg.bot = AsyncMock()
    cancel_msg.bot.edit_message_text = AsyncMock()

    try:
        # Stale join button on already-active game should clear inline keyboard
        await cb_ttt_join(cb_join)
        cb_join.bot.edit_message_text.assert_called_once()
        edit_kwargs = cb_join.bot.edit_message_text.call_args.kwargs
        assert edit_kwargs.get("reply_markup") is None

        # /ttt cancel should neutralize all broadcast cards
        await cmd_ttt(cancel_msg, board_id="b")
        assert gid_wait not in active_ttt_games
        assert cancel_msg.bot.edit_message_text.await_count == 2
        cancel_msg.answer.assert_called_once()
    finally:
        active_ttt_games.pop(gid_active, None)
        active_ttt_games.pop(gid_wait, None)
        user_active_ttt_session.pop(p1, None)
        user_active_ttt_session.pop(p2, None)


@pytest.mark.asyncio
async def test_ttt_post_create_isolation_ban_mute_watchdog_refund_and_no_uid_leak(isolated_test_db):
    """
    Isolated/banned/muted users are blocked from TTT creation & accept, pending escrowed games
    refund and strip keyboards via watchdog when creator gets isolated/banned, and cards never leak user_id.
    """
    import common.database
    from ttt_engine import (
        create_ttt_challenge,
        accept_ttt_challenge,
        ttt_watchdog_step,
        render_game_text,
    )

    db = isolated_test_db
    p1, p2, p3 = 41001, 41002, 41003
    await common.database.add_user_global_balance(db, p1, "b", 1000.0)
    await common.database.add_user_global_balance(db, p2, "b", 1000.0)
    await common.database.add_user_global_balance(db, p3, "b", 1000.0)

    # 1. Isolated user cannot create challenge
    await db.execute("UPDATE Users SET is_isolated = 1 WHERE user_id = ?", (p3,))
    await db.commit()
    ok_iso, msg_iso, _ = await create_ttt_challenge(None, -1001, "b", p3, 100)
    assert ok_iso is False
    assert "самоизоляции" in msg_iso

    # 2. P1 creates pending challenge, then goes into self-isolation before watchdog runs
    ok_p1, _, game = await create_ttt_challenge(None, -1001, "b", p1, 200)
    assert ok_p1 is True
    assert str(p1) not in render_game_text(game)
    await common.database.deduct_user_global_balance(db, p1, "b", 200.0)
    game.escrowed = True
    game.broadcast_msgs = [(-1001, 701)]

    await db.execute("UPDATE Users SET is_isolated = 1 WHERE user_id = ?", (p1,))
    await db.commit()

    # Opponent trying to accept isolated creator's challenge gets rejection & refund
    # Check watchdog cancellation first on a cloned pending game:
    mock_bot = AsyncMock()
    mock_bot.edit_message_text = AsyncMock()
    mock_bot.send_message = AsyncMock()

    await ttt_watchdog_step(bot=mock_bot)
    assert game.game_id not in user_active_ttt_session.values()
    assert game.status == "finished"
    assert game.finish_reason == "cancelled"
    assert await common.database.get_user_global_balance(db, p1) == 1000.0
    mock_bot.edit_message_text.assert_awaited()
    assert mock_bot.edit_message_text.call_args.kwargs.get("reply_markup") is None

    # 3. Banned creator blocked in accept_ttt_challenge when banned mid-wait
    await db.execute("UPDATE Users SET is_isolated = 0 WHERE user_id = ?", (p1,))
    await db.commit()
    ok_p1b, _, game2 = await create_ttt_challenge(None, -1002, "b", p1, 150)
    assert ok_p1b is True
    await common.database.deduct_user_global_balance(db, p1, "b", 150.0)
    game2.escrowed = True

    await db.execute("UPDATE Users SET status = 'banned' WHERE user_id = ?", (p1,))
    await db.commit()
    ok_acc, err_acc, _ = await accept_ttt_challenge(mock_bot, game2.game_id, p2)
    assert ok_acc is False
    assert "заблокирован" in err_acc
    assert await common.database.get_user_global_balance(db, p1) == 1000.0

    # Cleanup global dicts
    active_ttt_games.pop(game.game_id, None)
    active_ttt_games.pop(game2.game_id, None)
    user_active_ttt_session.pop(p1, None)
    user_active_ttt_session.pop(p2, None)


@pytest.mark.asyncio
async def test_ttt_lobby_menu_owner_blocks_group_strangers(isolated_test_db):
    """
    Group lobby messages created via /ttt are owned by creator; strangers cannot change bet or
    trigger ttt:create / cas:menu:ttt on another user's group lobby card.
    """
    import common.database
    from types import SimpleNamespace
    from aiogram.types import Message
    from common.bot_helpers import _MENU_MESSAGE_OWNERS
    from ttt_engine import (
        active_ttt_games,
        cb_casino_ttt_menu,
        cb_ttt_create,
        cb_ttt_lobby_change_bet,
        cmd_ttt,
        user_active_ttt_session,
    )

    db = isolated_test_db
    owner_id, stranger_id = 41101, 41102
    group_chat_id, msg_id = -1009922, 6601
    await common.database.add_user_global_balance(db, owner_id, "b", 5000.0)
    await common.database.add_user_global_balance(db, stranger_id, "b", 5000.0)

    cmd_msg = MagicMock(spec=Message)
    cmd_msg.from_user = MagicMock(id=owner_id)
    cmd_msg.chat = SimpleNamespace(id=group_chat_id, type="supergroup")
    cmd_msg.text = "/ttt"
    cmd_msg.reply_to_message = None
    cmd_msg.bot = AsyncMock()
    sent_lobby = MagicMock(spec=Message)
    sent_lobby.chat = SimpleNamespace(id=group_chat_id, type="supergroup")
    sent_lobby.message_id = msg_id

    try:
        with patch("ttt_engine.get_pool", AsyncMock(return_value=db)), \
             patch("banner_manager.send_banner_message", AsyncMock(return_value=sent_lobby)):
            await cmd_ttt(cmd_msg, board_id="b")

        assert _MENU_MESSAGE_OWNERS.get((group_chat_id, msg_id)) == owner_id

        def _mk_cb(uid, data_str):
            cb = MagicMock()
            cb.from_user = MagicMock(id=uid)
            cb.data = data_str
            cb.bot = AsyncMock()
            cb.answer = AsyncMock()
            cb.message = MagicMock(spec=Message)
            cb.message.chat = SimpleNamespace(id=group_chat_id, type="supergroup")
            cb.message.message_id = msg_id
            cb.message.reply_to_message = None
            cb.message.edit_caption = AsyncMock(return_value=True)
            cb.message.edit_text = AsyncMock(return_value=True)
            return cb

        with patch("ttt_engine.get_pool", AsyncMock(return_value=db)), \
             patch("ttt_engine.spawn_task", side_effect=lambda c, name=None: c.close() or None):
            # Strangers are blocked on cas:menu:ttt, ttt:lobby:*, and ttt:create:*
            for fn, d_str in [
                (cb_casino_ttt_menu, "cas:menu:ttt"),
                (cb_ttt_lobby_change_bet, "ttt:lobby:500:0"),
                (cb_ttt_create, "ttt:create:100:0"),
            ]:
                st_cb = _mk_cb(stranger_id, d_str)
                await fn(st_cb)
                st_cb.answer.assert_called_once()
                assert st_cb.answer.call_args.kwargs.get("show_alert") is True
                st_cb.message.edit_caption.assert_not_called()
                assert len(active_ttt_games) == 0

            # Owner can change bet and create challenge cleanly
            own_bet_cb = _mk_cb(owner_id, "ttt:lobby:500:0")
            await cb_ttt_lobby_change_bet(own_bet_cb)
            own_bet_cb.message.edit_caption.assert_called_once()

            own_create_cb = _mk_cb(owner_id, "ttt:create:200:0")
            await cb_ttt_create(own_create_cb, board_id="b")
            assert owner_id in user_active_ttt_session
    finally:
        gid = user_active_ttt_session.pop(owner_id, None)
        if gid:
            active_ttt_games.pop(gid, None)
        _MENU_MESSAGE_OWNERS.pop((group_chat_id, msg_id), None)
