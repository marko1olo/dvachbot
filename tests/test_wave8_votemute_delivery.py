# -*- coding: utf-8 -*-
"""
tests/test_wave8_votemute_delivery.py — Regression tests for Wave 8 votemute & event-push delivery fixes.
"""

import inspect
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import event_push_engine
import shared_state
import votemute_engine


async def _seed_posts(db, user_id: int, board_id: str, count: int, age_sec: float = 3600.0, is_shadow: int = 0):
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)", (board_id, board_id))
    base_ts = time.time() - age_sec
    for i in range(count):
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES (?, ?, '{}', ?, ?)",
            (board_id, user_id, base_ts - i * 10, is_shadow),
        )
    await db.commit()


# ---------------------------------------------------------------------------
# 1. Recipient prioritization & blocked exclusion
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_prioritize_active_recipients_orders_eligible_first_and_excludes_blocked(isolated_test_db):
    db = isolated_test_db
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")

    ghost_1, ghost_2 = 1001, 1002
    recent_2 = 2001       # 2 posts/7d
    eligible_5 = 3001     # 5 posts/7d
    eligible_12 = 3002    # 12 posts/7d
    blocked_20 = 4001     # 20 posts/7d, but status='blocked'
    shadow_10 = 5001      # 10 shadow posts only -> treated as ghost

    await _seed_posts(db, recent_2, "b", 2, age_sec=120)
    await _seed_posts(db, eligible_5, "b", 5, age_sec=300)
    await _seed_posts(db, eligible_12, "b", 12, age_sec=600)
    await _seed_posts(db, blocked_20, "b", 20, age_sec=60)
    await _seed_posts(db, shadow_10, "b", 10, age_sec=60, is_shadow=1)

    await db.execute(
        "INSERT INTO Users (user_id, board_id, status) VALUES (?, 'b', 'blocked')",
        (blocked_20,),
    )
    await db.commit()

    candidates = [ghost_1, shadow_10, blocked_20, recent_2, ghost_2, eligible_5, eligible_12]
    ordered = await event_push_engine._prioritize_active_recipients(candidates, "b", db=db)

    assert blocked_20 not in ordered
    assert ordered[:2] == [eligible_12, eligible_5]
    assert ordered[2] == recent_2
    assert set(ordered[3:]) == {ghost_1, shadow_10, ghost_2}


@pytest.mark.asyncio
async def test_prioritize_active_recipients_falls_back_when_db_unavailable():
    with patch("common.db_pool.get_pool", side_effect=RuntimeError("db down")):
        ordered = await event_push_engine._prioritize_active_recipients([9, 5, 9, 2], "b")
    assert ordered == [9, 5, 2]


# ---------------------------------------------------------------------------
# 2. Cooldown slicing, per-event dedup, 60s votemute window, RetryAfter
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cooldown_not_mutated_past_max_recipients(isolated_test_db):
    event_push_engine._user_event_cooldowns.clear()
    event_push_engine._user_event_instance_ts.clear()

    sent_to: list[int] = []

    async def fake_send(chat_id, text, parse_mode=None, reply_markup=None):
        sent_to.append(chat_id)
        return SimpleNamespace(message_id=100 + chat_id)

    mock_bot = SimpleNamespace(send_message=AsyncMock(side_effect=fake_send))
    users = [11, 22, 33, 44, 55]

    with patch.object(event_push_engine, "_MAX_RECIPIENTS", 2), \
         patch.object(event_push_engine, "_SEND_DELAY_SEC", 0.0), \
         patch("common.db_pool.get_pool", return_value=isolated_test_db):
        cnt = await event_push_engine.push_event_to_board(
            bot=mock_bot,
            board_id="b",
            event_type="duel_open",
            headline="DUEL",
            body_lines=["line"],
            user_ids=users,
            event_id="duel_1",
        )

    assert cnt == 2
    assert sent_to == [11, 22]
    assert (11, "duel_open") in event_push_engine._user_event_cooldowns
    assert (22, "duel_open") in event_push_engine._user_event_cooldowns
    # Users sliced past [:_MAX_RECIPIENTS] MUST NOT be poisoned in cooldowns
    for untouched in (33, 44, 55):
        assert (untouched, "duel_open") not in event_push_engine._user_event_cooldowns
        assert (untouched, "duel_open", "duel_1") not in event_push_engine._user_event_instance_ts


@pytest.mark.asyncio
async def test_distinct_votemute_respects_300s_cooldown_and_24h_activity(isolated_test_db):
    """Distinct votemute_open pushes require 24h board posts and obey the 300s cooldown."""
    event_push_engine._user_event_cooldowns.clear()
    event_push_engine._user_event_instance_ts.clear()

    clock = [1000.0]
    mock_bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))
    recipients = [101, 102, 103]
    for uid in recipients:
        await _seed_posts(isolated_test_db, uid, "b", 1, age_sec=3600.0)
    stale_uid = 104
    await _seed_posts(isolated_test_db, stale_uid, "b", 1, age_sec=48 * 3600.0)

    with patch.object(event_push_engine.time, "monotonic", side_effect=lambda: clock[0]), \
         patch.object(event_push_engine, "_SEND_DELAY_SEC", 0.0), \
         patch("common.db_pool.get_pool", return_value=isolated_test_db):
        # First votemute #632030 reaches only 24h-active posters (stale_uid excluded)
        s1 = await event_push_engine.push_votemute_open(
            bot=mock_bot, board_id="b", post_num=632030, user_ids=recipients + [stale_uid], event_id="vm_1_632030"
        )
        assert s1 == 3

        # Same event_id 247s later -> deduplicated (0 sent)
        clock[0] = 1247.0
        s_dup = await event_push_engine.push_votemute_open(
            bot=mock_bot, board_id="b", post_num=632030, user_ids=recipients, event_id="vm_1_632030"
        )
        assert s_dup == 0

        # Distinct votemute #632055 247s later -> blocked by 300s votemute_open cooldown
        s2_blocked = await event_push_engine.push_votemute_open(
            bot=mock_bot, board_id="b", post_num=632055, user_ids=recipients, event_id="vm_2_632055"
        )
        assert s2_blocked == 0

        # Distinct votemute #632055 at 301s -> allowed once 300s cooldown expires
        clock[0] = 1301.0
        s2 = await event_push_engine.push_votemute_open(
            bot=mock_bot, board_id="b", post_num=632055, user_ids=recipients, event_id="vm_2_632055"
        )
        assert s2 == 3

        # Third distinct votemute only 10s later -> throttled by 300s anti-spam window
        clock[0] = 1311.0
        s3 = await event_push_engine.push_votemute_open(
            bot=mock_bot, board_id="b", post_num=632099, user_ids=recipients, event_id="vm_3_632099"
        )
        assert s3 == 0


@pytest.mark.asyncio
async def test_push_event_retries_on_telegram_retry_after(isolated_test_db):
    event_push_engine._user_event_cooldowns.clear()
    event_push_engine._user_event_instance_ts.clear()

    calls = 0

    async def flaky_send(chat_id, text, parse_mode=None, reply_markup=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TelegramRetryAfter(method=MagicMock(), message="Flood control", retry_after=1)
        return SimpleNamespace(message_id=777)

    mock_bot = SimpleNamespace(send_message=AsyncMock(side_effect=flaky_send))
    sleep_calls: list[float] = []

    async def fake_sleep(delay):
        sleep_calls.append(delay)

    with patch.object(event_push_engine.asyncio, "sleep", side_effect=fake_sleep), \
         patch("common.db_pool.get_pool", return_value=isolated_test_db):
        sent = await event_push_engine.push_event_to_board(
            bot=mock_bot,
            board_id="b",
            event_type="duel_open",
            headline="DUEL",
            body_lines=["go"],
            user_ids=[501],
            event_id="duel_retry",
        )

    assert sent == 1
    assert calls == 2
    assert any(1.4 <= d <= 5.0 for d in sleep_calls)


# ---------------------------------------------------------------------------
# 3. _build_deeplink(?start=...) and reply_markup forwarding + default drift
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_build_deeplink_and_reply_markup_forwarded(isolated_test_db):
    assert event_push_engine._build_deeplink("@dvach_chatbot", "duel_open") == "https://t.me/dvach_chatbot"
    assert (
        event_push_engine._build_deeplink("@dvach_chatbot", "duel_open", start_payload="duel_42")
        == "https://t.me/dvach_chatbot?start=duel_42"
    )
    assert (
        event_push_engine._build_deeplink("@dvach_chatbot", "rr_open", start_payload="rr 99")
        == "https://t.me/dvach_chatbot?start=rr%2099"
    )

    event_push_engine._user_event_cooldowns.clear()
    event_push_engine._user_event_instance_ts.clear()
    custom_kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Accept", callback_data="duel:accept:42")]]
    )
    mock_bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=9)))

    with patch.object(event_push_engine, "_SEND_DELAY_SEC", 0.0), \
         patch("common.db_pool.get_pool", return_value=isolated_test_db):
        await event_push_engine.push_event_to_board(
            bot=mock_bot,
            board_id="b",
            event_type="duel_open",
            headline="H",
            body_lines=["b"],
            user_ids=[701],
            reply_markup=custom_kb,
            start_payload="duel_42",
        )
    assert mock_bot.send_message.call_args.kwargs["reply_markup"] is custom_kb

    mock_bot.send_message.reset_mock()
    event_push_engine._user_event_cooldowns.clear()
    with patch.object(event_push_engine, "_SEND_DELAY_SEC", 0.0), \
         patch("common.db_pool.get_pool", return_value=isolated_test_db):
        await event_push_engine.push_event_to_board(
            bot=mock_bot,
            board_id="b",
            event_type="duel_open",
            headline="H",
            body_lines=["b"],
            user_ids=[702],
            start_payload="duel_77",
        )
    sent_kb = mock_bot.send_message.call_args.kwargs["reply_markup"]
    assert sent_kb.inline_keyboard[0][0].url == "https://t.me/dvach_chatbot?start=duel_77"

    # Helper wrappers expose reply_markup & start_payload and forward them
    for fn, kwargs in (
        (event_push_engine.push_duel_open, {"challenger_anon_id": "A", "amount": 50}),
        (event_push_engine.push_rr_open, {"challenger_anon_id": "A", "bet": 50}),
        (event_push_engine.push_raid_oligarch, {"oligarch_anon_id": "A", "oligarch_balance": 10000, "potential_loot": 500}),
        (event_push_engine.push_votemute_open, {"post_num": 555}),
    ):
        with patch("event_push_engine.push_event_to_board", new_callable=AsyncMock, return_value=1) as mock_push:
            await fn(bot=mock_bot, board_id="b", reply_markup=custom_kb, start_payload="sp_1", **kwargs)
            assert mock_push.call_args.kwargs["reply_markup"] is custom_kb
            assert mock_push.call_args.kwargs["start_payload"] == "sp_1"


def test_push_votemute_open_default_votes_req_is_5():
    sig = inspect.signature(event_push_engine.push_votemute_open)
    assert sig.parameters["votes_req"].default == 5
    assert sig.parameters["votes_req"].default == votemute_engine.VOTES_REQUIRED


# ---------------------------------------------------------------------------
# 4. callback_votemute_vote resolves vm["board_id"] BEFORE mute/eligibility
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_callback_votemute_vote_resolves_target_board_before_checks(isolated_test_db):
    db = isolated_test_db
    await votemute_engine.ensure_votemute_tables(db)
    votemute_engine.active_votemutes.clear()

    target_id = 88010
    post_num = 77010
    voter_id = 88011
    now = time.time()

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('sex', '/sex/')")
    vm_key = votemute_engine.generate_votemute_key(target_id, post_num)
    await db.execute(
        """INSERT INTO Votemutes (vote_id, board_id, target_id, post_num, initiator_id, created_at, expires_at, status, yes_votes, no_votes, required_votes, broadcast_msgs)
           VALUES (?, 'sex', ?, ?, ?, ?, ?, 'active', 1, 0, 3, '[]')""",
        (vm_key, target_id, post_num, 88012, now, now + 600),
    )
    await db.commit()

    seen_boards: list[tuple[str, str]] = []

    async def spy_mute(_db, _uid, b_id):
        seen_boards.append(("mute", b_id))
        return False, False

    async def spy_elig(_uid, b_id, db=None):
        seen_boards.append(("elig", b_id))
        return False, "denied"

    token = votemute_engine.get_votemute_callback_token(target_id, post_num)
    cb = AsyncMock()
    cb.data = f"vm_vote:yes:{token}"
    cb.from_user = SimpleNamespace(id=voter_id)
    cb.message = None
    cb.bot = AsyncMock()
    cb.answer = AsyncMock()

    with patch("votemute_engine.get_pool", return_value=db), \
         patch("votemute_engine._check_public_and_shadow_mute", side_effect=spy_mute), \
         patch("votemute_engine.check_voter_eligibility", side_effect=spy_elig):
        # Middleware passes wrong board_id="b"; callback MUST resolve vm["board_id"] == "sex" first!
        await votemute_engine.callback_votemute_vote(cb, board_id="b")

    assert seen_boards == [("mute", "sex"), ("elig", "sex")]


# ---------------------------------------------------------------------------
# 5. Small-board global >=5 posts/7d eligibility fallback
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_small_board_eligibility_falls_back_to_global_activity(isolated_test_db):
    db = isolated_test_db
    # /sex/ has only 1 locally eligible user (< 10)
    await _seed_posts(db, 91001, "sex", 5, age_sec=600)
    # Candidate voter has 5 posts on /b/, 0 on /sex/
    voter_global = 91002
    await _seed_posts(db, voter_global, "b", 5, age_sec=600)
    # Inactive voter has only 3 posts globally
    voter_inactive = 91003
    await _seed_posts(db, voter_inactive, "b", 3, age_sec=600)

    ok_global, reason_global = await votemute_engine.check_voter_eligibility(voter_global, "sex", db=db)
    assert ok_global is True
    assert reason_global == ""

    ok_inactive, _ = await votemute_engine.check_voter_eligibility(voter_inactive, "sex", db=db)
    assert ok_inactive is False

    # Now make /b/ a large board with 10 locally eligible users -> strict per-board check applies
    for i in range(10):
        await _seed_posts(db, 92000 + i, "b", 5, age_sec=600)
    sex_only_voter = 92999
    await _seed_posts(db, sex_only_voter, "sex", 5, age_sec=600)

    ok_strict, _ = await votemute_engine.check_voter_eligibility(sex_only_voter, "b", db=db)
    assert ok_strict is False


# ---------------------------------------------------------------------------
# 6. sweep_expired_votemutes closes cards + RetryAfter in _sync_all_votemute_cards
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sweep_expired_votemutes_updates_expired_cards_and_handles_retry_after(isolated_test_db):
    db = isolated_test_db
    await votemute_engine.ensure_votemute_tables(db)
    votemute_engine.active_votemutes.clear()

    now = time.time()
    vote_id = votemute_engine.generate_votemute_key(66001, 55001)
    bcast = [[111, 222], [333, 444]]
    await db.execute(
        """INSERT INTO Votemutes (vote_id, board_id, target_id, post_num, initiator_id, created_at, expires_at, status, yes_votes, no_votes, required_votes, card_chat_id, card_message_id, broadcast_msgs)
           VALUES (?, 'b', 66001, 55001, 66002, ?, ?, 'active', 1, 0, 3, 111, 222, ?)""",
        (vote_id, now - 700, now - 10, json.dumps(bcast)),
    )
    await db.commit()

    edited_calls: list[tuple[int, int, str]] = []
    retry_once = {"done": False}

    async def fake_edit_caption(chat_id, message_id, caption, reply_markup=None, parse_mode=None):
        if chat_id == 111 and not retry_once["done"]:
            retry_once["done"] = True
            raise TelegramRetryAfter(method=MagicMock(), message="Flood", retry_after=1)
        if chat_id == 333:
            raise TelegramBadRequest(method=MagicMock(), message="there is no caption in the message to edit")
        edited_calls.append((chat_id, message_id, caption))

    async def fake_edit_text(chat_id, message_id, text, reply_markup=None, parse_mode=None):
        edited_calls.append((chat_id, message_id, text))

    mock_bot = SimpleNamespace(
        edit_message_caption=AsyncMock(side_effect=fake_edit_caption),
        edit_message_text=AsyncMock(side_effect=fake_edit_text),
    )

    with patch.object(votemute_engine.asyncio, "sleep", new_callable=AsyncMock):
        swept = await votemute_engine.sweep_expired_votemutes(db=db, bot=mock_bot)

    assert swept == 1
    assert len(edited_calls) == 2
    by_msg = {(c[0], c[1]): c[2] for c in edited_calls}
    assert set(by_msg.keys()) == {(111, 222), (333, 444)}
    assert "ВРЕМЯ ВЫШЛО" in by_msg[(111, 222)]
    assert by_msg[(333, 444)] == "⌛ Закрыто: кворум не набран"


# ---------------------------------------------------------------------------
# 7. cmd_votemute persists broadcast_msgs right after initiator card send
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cmd_votemute_persists_initiator_broadcast_msgs_immediately(isolated_test_db):
    db = isolated_test_db
    await votemute_engine.ensure_votemute_tables(db)
    votemute_engine.active_votemutes.clear()

    shared_state.board_data["b"] = {"users": {"active": {101, 102}, "banned": set()}, "mutes": {}}

    mock_msg = AsyncMock()
    mock_msg.from_user = SimpleNamespace(id=101)
    mock_msg.chat = SimpleNamespace(id=-100123)
    mock_msg.text = "/votemute 778899"
    mock_msg.caption = None
    mock_msg.reply_to_message = None
    mock_msg.bot = AsyncMock(id=99999)
    sent_card = SimpleNamespace(chat=SimpleNamespace(id=-100123), message_id=4567)
    mock_msg.answer = AsyncMock(return_value=sent_card)
    mock_msg.answer_photo = AsyncMock(return_value=sent_card)
    mock_msg.answer_video = AsyncMock(return_value=sent_card)

    spawned_coros: list = []

    def capture_spawn(coro, name=None):
        spawned_coros.append(coro)
        coro.close()
        return MagicMock()

    with patch("votemute_engine.get_pool", return_value=db), \
         patch("votemute_engine._resolve_target_from_message", return_value=(778899, 555666)), \
         patch("votemute_engine._check_public_and_shadow_mute", return_value=(False, False)), \
         patch("votemute_engine.check_voter_eligibility", return_value=(True, "")), \
         patch("votemute_engine.check_user_unbribable_mute", return_value=(False, 0)), \
         patch("banner_manager.get_banner_file", return_value=("", None)), \
         patch("common.task_manager.spawn_task", side_effect=capture_spawn), \
         patch("votemute_engine.spawn_task", side_effect=capture_spawn):
        await votemute_engine.cmd_votemute(mock_msg, board_id="b")

    vm_key = votemute_engine.generate_votemute_key(555666, 778899)
    async with db.execute(
        "SELECT card_chat_id, card_message_id, broadcast_msgs FROM Votemutes WHERE vote_id = ?",
        (vm_key,),
    ) as cur:
        row = await cur.fetchone()

    assert row is not None
    assert row[0] == -100123
    assert row[1] == 4567
    assert json.loads(row[2]) == [[-100123, 4567]]
