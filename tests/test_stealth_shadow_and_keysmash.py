# -*- coding: utf-8 -*-
import pytest
import time
from unittest import mock
import asyncio

import shared_state
from common.spam_filter import (
    is_actual_keysmash_or_gibberish,
    check_short_gibberish_flood,
    check_flood,
    check_link_or_ad_spam,
    check_stop_words_violation,
    reset_stop_words_tracker,
    reset_short_gibberish_tracker,
    set_spam_filter_words,
    evaluate_message_for_autoshadowmute,
    _short_gibberish_tracker,
    _user_request_timestamps,
    _stop_words_violation_tracker,
)
from handlers.message_router import process_shadow_reject


@pytest.fixture(autouse=True)
def clean_test_state():
    reset_short_gibberish_tracker()
    reset_stop_words_tracker()
    _user_request_timestamps.clear()
    shared_state.shadow_fake_post_counters.clear()
    set_spam_filter_words('b', set())
    set_spam_filter_words('ALL', set())
    yield
    reset_short_gibberish_tracker()
    reset_stop_words_tracker()
    _user_request_timestamps.clear()
    shared_state.shadow_fake_post_counters.clear()
    set_spam_filter_words('b', set())
    set_spam_filter_words('ALL', set())


def test_is_actual_keysmash_or_gibberish():
    """
    Verifies is_actual_keysmash_or_gibberish:
    - Normal conversational Russian phrases (e.g. Zagesi's messages) -> False
    - Actual keyboard home-row smashes and consonant gibberish -> True
    """
    # 1. Zagesi's legitimate conversation phrases -> MUST return False!
    zagesi_phrases = [
        "жаль не нашел",
        "но увидишь кидай",
        "он оч изменился",
        "привет всем",
        "как дела?",
        "до встречи",
        "встреча завтра",
        "взгляд в окно",
        "всплеск эмоций",
        "агентство новостей",
        "все норм",
        "спс",
        "ппц",
        "крч",
        "хаха",
        "ахаха",
    ]
    for phrase in zagesi_phrases:
        assert is_actual_keysmash_or_gibberish(phrase) is False, f"Legitimate phrase '{phrase}' falsely marked as keysmash!"

    # 2. Actual keysmash and consonant gibberish -> MUST return True!
    keysmash_phrases = [
        "asdfgh",
        "фывпрлдж",
        "fgh fgh",
        "fhgx",
        "jkl",
        "фывпр",
        "asdasd",
        "fghfgh",
        "ываыва",
        "aaaa",
        "фффф",
        "qwerqwer",
        "zxcvbnm",
        "sdfghjk",
        "))))",
        "1111",
    ]
    for smash in keysmash_phrases:
        assert is_actual_keysmash_or_gibberish(smash) is True, f"Real keysmash '{smash}' failed to be recognized!"


def test_check_short_gibberish_flood_oldfag_trust_scaling():
    """
    - A user with 100k posts sends 3 short phrases in rapid succession -> NOT muted!
    - A newbie/spammer sends 'asdf' 3 times in 2 seconds -> MUTED!
    """
    base_ts = 1000.0

    # Oldfag with 100,000 posts: sends 3 short conversational phrases
    oldfag_id = 11111
    is_fl1, _, _ = check_short_gibberish_flood(oldfag_id, "жаль не нашел", now_ts=base_ts, posts_count=100000)
    is_fl2, _, _ = check_short_gibberish_flood(oldfag_id, "но увидишь кидай", now_ts=base_ts + 0.5, posts_count=100000)
    is_fl3, _, _ = check_short_gibberish_flood(oldfag_id, "он оч изменился", now_ts=base_ts + 1.0, posts_count=100000)

    assert not is_fl1
    assert not is_fl2
    assert not is_fl3, "Oldfag sending normal short phrases must NEVER be muted!"

    # Even if oldfag sends actual keysmash, their fast limit is raised to 12
    for i in range(11):
        is_fl, _, _ = check_short_gibberish_flood(oldfag_id, "asdf", now_ts=base_ts + 2.0 + (i * 0.1), posts_count=100000)
        assert not is_fl, f"Oldfag with 100k posts should tolerate up to 11 keysmashes, failed at {i+1}"

    # Spammer (newbie, posts_count=5) sending 'asdf' 3 times in 2 seconds -> MUTED!
    spammer_id = 22222
    s_fl1, _, d1 = check_short_gibberish_flood(spammer_id, "asdf", now_ts=base_ts, posts_count=5)
    assert not s_fl1
    assert d1 == 0

    s_fl2, _, d2 = check_short_gibberish_flood(spammer_id, "asdf", now_ts=base_ts + 0.5, posts_count=5)
    assert not s_fl2
    assert d2 == 0

    s_fl3, s_reason3, d3 = check_short_gibberish_flood(spammer_id, "asdf", now_ts=base_ts + 1.0, posts_count=5)
    assert s_fl3 is True, "Spammer sending 3 keysmashes in 1s must be muted!"
    assert "Спам-флуд короткой рандомной херней/keysmash" in s_reason3
    assert d3 > 0


def test_check_flood_unclamped_for_oldfags():
    """
    Verifies that check_flood does not artificially clamp burst_limit to 5 for oldfags (posts_count >= 500).
    For posts_count=500 (oldfag tier), burst_limit is 14 (not 5!).
    """
    oldfag_id = 33333
    board_id = "b"
    base_ts = 2000.0

    # Oldfag sends 10 rapid messages in 3 seconds (under their tier_burst of 14)
    for i in range(10):
        is_fl, reason = check_flood(
            user_id=oldfag_id,
            board_id=board_id,
            now_ts=base_ts + (i * 0.2),
            posts_count=600,
            is_media=False,
            media_group_id=None
        )
        assert not is_fl, f"Message {i+1} falsely blocked for oldfag: {reason}"

    # Meanwhile, newbie (posts_count=0) with burst_limit=8 is blocked on the 9th message
    newbie_id = 44444
    for i in range(8):
        is_fl, _ = check_flood(
            user_id=newbie_id,
            board_id=board_id,
            now_ts=base_ts + (i * 0.2),
            posts_count=0,
            is_media=False,
            media_group_id=None
        )
        assert not is_fl

    is_fl_newbie_9, reason_9 = check_flood(
        user_id=newbie_id,
        board_id=board_id,
        now_ts=base_ts + 1.8,
        posts_count=0,
        is_media=False,
        media_group_id=None
    )
    assert is_fl_newbie_9 is True, "Newbie must be burst limited at 9th message!"
    assert "Burst флуд" in reason_9


@pytest.mark.asyncio
async def test_process_shadow_reject_stealth_and_increment():
    """
    Verifies process_shadow_reject:
    1. Smooth post numbering increment strictly by +1 (no random jumping holes 1..3).
    2. BroadcastConfig recipients={ctx.user_id} and reply_info=None (author receives formatted post cleanly).
    3. Retains realistic delay (0.5..1.5s).
    """
    user_id = 55555
    board_id = "b"
    mock_bot = mock.AsyncMock()

    shared_state.state['post_counter'] = 100
    ctx = shared_state.ShadowRejectContext(
        bot=mock_bot,
        board_id=board_id,
        user_id=user_id,
        content={"type": "text", "text": "Тестовое теневое сообщение"},
        reply_to_post=None,
        stream='ru',
        reply_to_message_id=98765
    )

    with mock.patch("handlers.message_router.send_message_to_users", mock.AsyncMock()) as mock_send, \
         mock.patch("handlers.message_router.format_header", mock.AsyncMock(side_effect=lambda b, p, u, stream='ru': f"Пост #{p}")), \
         mock.patch("asyncio.sleep", mock.AsyncMock()) as mock_sleep:

        # 1st shadow post
        await process_shadow_reject(ctx)

        key = (board_id, user_id)
        assert shared_state.shadow_fake_post_counters[key] == 101, "First post must increment floor strictly by +1!"
        mock_send.assert_called_once()
        b_config = mock_send.call_args[0][0]
        assert b_config.recipients == {user_id}
        assert b_config.reply_info is None
        assert b_config.content['post_num'] == 101
        assert b_config.content['is_shadow_reject'] is True

        # 2nd shadow post
        mock_send.reset_mock()
        await process_shadow_reject(ctx)
        assert shared_state.shadow_fake_post_counters[key] == 102, "Second post must increment strictly by +1 (102)!"
        mock_send.assert_called_once()
        assert mock_send.call_args[0][0].content['post_num'] == 102

        # 3rd shadow post
        mock_send.reset_mock()
        await process_shadow_reject(ctx)
        assert shared_state.shadow_fake_post_counters[key] == 103, "Third post must increment strictly by +1 (103)!"
        mock_send.assert_called_once()
        assert mock_send.call_args[0][0].content['post_num'] == 103

        # Sleep verification: called with values between 0.5 and 1.5s
        assert mock_sleep.call_count >= 3
        for call_args in mock_sleep.call_args_list:
            slept_time = call_args[0][0]
            assert 0.5 <= slept_time <= 1.5


def test_baklop5_spammer_detection():
    """
    Verifies detection of Baklop5 attack patterns:
    - Keysmash words: 'fgh', 'fhgx' -> detected by is_actual_keysmash_or_gibberish
    - Rapid 15 msgs / 2 sec burst -> caught by check_flood at 6th message
    """
    baklop_uid = 6199965905
    board_id = "b"
    base_ts = 3000.0

    # 1. Keysmash detection
    assert is_actual_keysmash_or_gibberish("fgh") is True
    assert is_actual_keysmash_or_gibberish("fhgx") is True

    # 2. Burst flood: 15 messages in 2 seconds (burst_limit=8 -> 9th message triggers)
    for i in range(8):
        is_fl, _ = check_flood(baklop_uid, board_id, now_ts=base_ts + (i * 0.1), posts_count=0)
        assert not is_fl

    is_fl_9, reason = check_flood(baklop_uid, board_id, now_ts=base_ts + 0.9, posts_count=0)
    assert is_fl_9 is True
    assert "Burst флуд" in reason


def test_kibana7_spammer_detection():
    """
    Verifies detection of Kibana7 attack patterns:
    - External Telegram channel invite spam: 't.me/govnachh'
    - check_link_or_ad_spam blocks on first attempt for non-whitelisted users
    """
    kibana_uid = 9134685790
    board_id = "b"
    base_ts = 4000.0

    is_spam, reason = check_link_or_ad_spam(
        user_id=kibana_uid,
        board_id=board_id,
        text="Заходите на наш канал https://t.me/govnachh быстрее!",
        now_ts=base_ts
    )
    assert is_spam is True
    assert "Telegram ссылка/паблик" in reason or "Telegram-канала" in reason or "Авто-шедоумут" in reason


def test_stop_words_consecutive_violation_triggers_one_hour_shadowmute():
    """
    Verifies requirement 6:
    If a user sends >2 messages containing stop words in a 180s sliding window,
    triggers a 1-hour (3600s) shadowmute.
    """
    user_id = 77777
    board_id = "b"
    base_ts = 5000.0

    # Configure a test stop word
    set_spam_filter_words(board_id, {"запрещенка_тест", "скам_крипта"})

    # 1st message with stop word -> tracked, not yet muted
    fl1, _, dur1 = check_stop_words_violation(user_id, board_id, "привет запрещенка_тест тут", now_ts=base_ts)
    assert not fl1
    assert dur1 == 0

    # 2nd message with stop word -> tracked, not yet muted
    fl2, _, dur2 = check_stop_words_violation(user_id, board_id, "еще одна запрещенка_тест здесь", now_ts=base_ts + 10.0)
    assert not fl2
    assert dur2 == 0

    # Normal message without stop word -> not tracked in stop word counter
    fl_norm, _, _ = check_stop_words_violation(user_id, board_id, "просто обычный текст", now_ts=base_ts + 20.0)
    assert not fl_norm

    # 3rd message with stop word (>2 messages in 180s) -> TRIGGERS 1 HOUR SHADOWMUTE!
    fl3, reason3, dur3 = check_stop_words_violation(user_id, board_id, "скам_крипта налетайте", now_ts=base_ts + 30.0)
    assert fl3 is True
    assert "Спам запрещенными словами из стоп-листа" in reason3
    assert dur3 == 3600


@pytest.mark.asyncio
async def test_process_shadow_reject_syncs_with_db_max_post_num(isolated_test_db):
    """
    When state['post_counter'] lags behind live DB MAX(post_num) (e.g. due to a system post),
    process_shadow_reject must sync with live Posts MAX(post_num) so it never collides backwards.
    """
    db = isolated_test_db
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (500, 'b', 0, '{}', ?)",
        (time.time(),),
    )
    await db.commit()

    shared_state.state['post_counter'] = 100
    user_id = 55667
    ctx = shared_state.ShadowRejectContext(
        bot=mock.AsyncMock(),
        board_id="b",
        user_id=user_id,
        content={"type": "text", "text": "Тест синхронизации"},
        reply_to_post=None,
        stream="ru",
        reply_to_message_id=None,
    )

    with mock.patch("handlers.message_router.send_message_to_users", mock.AsyncMock()) as mock_send, \
         mock.patch("handlers.message_router.format_header", mock.AsyncMock(side_effect=lambda b, p, u, stream='ru': f"Пост #{p}")), \
         mock.patch("asyncio.sleep", mock.AsyncMock()):
        await process_shadow_reject(ctx)

    mock_send.assert_called_once()
    b_config = mock_send.call_args[0][0]
    assert b_config.content["post_num"] == 501
    assert shared_state.state["post_counter"] == 501


@pytest.mark.asyncio
async def test_early_shadow_drop_preserves_reply_to_real_and_own_fake_post(isolated_test_db):
    """
    Early shadow-muted reply must resolve reply_to_post and pass the replied-to message_id
    (not the deleted user message's id), and support replying to the user's own previous fake post.
    """
    from datetime import datetime, timedelta, UTC
    from handlers.message_router import (
        handle_message,
        _last_shadow_echo_ts,
        _shadow_message_to_post,
        _shadow_post_to_mid,
        _shadow_fake_posts,
    )

    db = isolated_test_db
    user_id = 55668
    board_id = "b"
    real_post_num = 700
    real_copy_mid = 4242

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)", (board_id, board_id))
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, ?, 999, '{\"type\":\"text\",\"text\":\"Real\"}', ?)",
        (real_post_num, board_id, time.time()),
    )
    await db.execute(
        "INSERT INTO PostCopies (post_num, recipient_id, message_id) VALUES (?, ?, ?)",
        (real_post_num, user_id, real_copy_mid),
    )
    await db.commit()

    shared_state.board_data[board_id] = {
        "shadow_mutes": {user_id: datetime.now(UTC) + timedelta(hours=1)},
        "user_settings": {},
        "users": {"active": set(), "banned": set()},
    }
    _last_shadow_echo_ts.clear()
    _shadow_message_to_post.clear()
    _shadow_post_to_mid.clear()
    _shadow_fake_posts.clear()

    # 1. Reply to real post copy in early shadow drop
    msg_reply_real = mock.MagicMock()
    msg_reply_real.from_user.id = user_id
    msg_reply_real.chat.id = user_id
    msg_reply_real.message_id = 99001
    msg_reply_real.bot = mock.AsyncMock()
    msg_reply_real.content_type = "text"
    msg_reply_real.text = "ответ на реальный пост"
    msg_reply_real.html_text = None
    msg_reply_real.caption = None
    msg_reply_real.delete = mock.AsyncMock()
    msg_reply_real.reply_to_message = mock.MagicMock()
    msg_reply_real.reply_to_message.message_id = real_copy_mid
    msg_reply_real.reply_to_message.chat.id = user_id
    msg_reply_real.reply_to_message.from_user = None

    captured_ctxs = []
    async def capture_shadow(s_ctx):
        captured_ctxs.append(s_ctx)

    def immediate_spawn(coro):
        if asyncio.iscoroutine(coro):
            coro.close()
        return mock.MagicMock()

    with mock.patch("handlers.message_router.is_admin", return_value=False), \
         mock.patch("handlers.message_router.process_shadow_reject", side_effect=capture_shadow), \
         mock.patch("handlers.message_router.spawn_task", side_effect=lambda c: asyncio.create_task(c)):
        await handle_message(msg_reply_real, board_id)
        await asyncio.sleep(0.05)

    assert len(captured_ctxs) == 1
    assert captured_ctxs[0].reply_to_post == real_post_num
    assert captured_ctxs[0].reply_to_message_id == real_copy_mid
    assert captured_ctxs[0].reply_to_message_id != msg_reply_real.message_id

    # 2. Record a fake post delivered to user (mid=8888, post_num=701) and reply to it
    fake_sent_msg = mock.MagicMock()
    fake_sent_msg.message_id = 8888
    with mock.patch("handlers.message_router.send_message_to_users", mock.AsyncMock(return_value=[(user_id, fake_sent_msg)])), \
         mock.patch("handlers.message_router.format_header", mock.AsyncMock(return_value="Пост #701")), \
         mock.patch("asyncio.sleep", mock.AsyncMock()):
        await process_shadow_reject(captured_ctxs[0])

    assert _shadow_message_to_post[(user_id, 8888)] == 701

    _last_shadow_echo_ts.clear()
    captured_ctxs.clear()

    msg_reply_fake = mock.MagicMock()
    msg_reply_fake.from_user.id = user_id
    msg_reply_fake.chat.id = user_id
    msg_reply_fake.message_id = 99002
    msg_reply_fake.bot = mock.AsyncMock()
    msg_reply_fake.content_type = "text"
    msg_reply_fake.text = "ответ на свой фейковый пост"
    msg_reply_fake.html_text = None
    msg_reply_fake.caption = None
    msg_reply_fake.delete = mock.AsyncMock()
    msg_reply_fake.reply_to_message = mock.MagicMock()
    msg_reply_fake.reply_to_message.message_id = 8888
    msg_reply_fake.reply_to_message.chat.id = user_id
    msg_reply_fake.reply_to_message.from_user = None

    with mock.patch("handlers.message_router.is_admin", return_value=False), \
         mock.patch("handlers.message_router.process_shadow_reject", side_effect=capture_shadow), \
         mock.patch("handlers.message_router.spawn_task", side_effect=lambda c: asyncio.create_task(c)):
        await handle_message(msg_reply_fake, board_id)
        await asyncio.sleep(0.05)

    assert len(captured_ctxs) == 1
    assert captured_ctxs[0].reply_to_post == 701
    assert captured_ctxs[0].reply_to_message_id == 8888


@pytest.mark.asyncio
async def test_shadow_reject_reserves_post_num_no_collision(isolated_test_db):
    from datetime import datetime, UTC
    from unittest.mock import AsyncMock, patch
    from handlers.message_router import process_shadow_reject
    from shared_state import ShadowRejectContext, shadow_fake_post_counters
    from common.database import create_post

    board_id = "b"
    shadow_uid = 920001
    normal_uid = 920002

    first_num = await create_post(
        board_id=board_id,
        author_id=normal_uid,
        content={"type": "text", "text": "Initial real post"},
        timestamp=datetime.now(UTC),
        stream="ru",
    )

    shadow_fake_post_counters.clear()
    captured = []

    async def fake_send(cfg):
        captured.append(cfg.content)

    ctx = ShadowRejectContext(
        bot=AsyncMock(),
        board_id=board_id,
        user_id=shadow_uid,
        content={"type": "text", "text": "Shadow post"},
        reply_to_post=None,
        stream="ru",
    )

    with patch("handlers.message_router.asyncio.sleep", new_callable=AsyncMock), \
         patch("handlers.message_router.send_message_to_users", side_effect=fake_send):
        await process_shadow_reject(ctx)

    assert len(captured) == 1
    fake_num = captured[0]["post_num"]
    assert fake_num > first_num

    next_real_num = await create_post(
        board_id=board_id,
        author_id=normal_uid,
        content={"type": "text", "text": "Next real post after shadow"},
        timestamp=datetime.now(UTC),
        stream="ru",
    )
    assert next_real_num > fake_num, (
        f"Real post #{next_real_num} collided with or trailed shadow fake post #{fake_num}"
    )


@pytest.mark.asyncio
async def test_pay_ignores_shadow_mute(isolated_test_db):
    import time
    from unittest.mock import AsyncMock, patch
    from main import cmd_pay

    db = isolated_test_db
    sender_id = 920010
    target_id = 920011
    board_id = "b"
    post_num = 820011

    await db.execute("INSERT OR REPLACE INTO Users (user_id, board_id, balance) VALUES (?, ?, ?)", (sender_id, board_id, 500))
    await db.execute("INSERT OR REPLACE INTO Users (user_id, board_id, balance) VALUES (?, ?, ?)", (target_id, board_id, 100))
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        (post_num, board_id, target_id, '{"type":"text","text":"Pay target"}', 1000.0),
    )
    expires_ts = time.time() + 1800.0
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at) VALUES (?, ?, ?, ?, ?)",
        (sender_id, board_id, "shadow", "", expires_ts),
    )
    await db.commit()

    msg = AsyncMock()
    msg.from_user.id = sender_id
    msg.text = f"/pay >>{post_num} 50"
    msg.reply_to_message = None
    msg.bot = AsyncMock()
    msg.answer = AsyncMock()
    msg.reply = AsyncMock()

    with patch("main.get_pool", new_callable=AsyncMock, return_value=db):
        await cmd_pay(msg, board_id, stream="ru")

    all_texts = [c[0][0] for c in msg.answer.call_args_list if c[0]] + [c[0][0] for c in msg.reply.call_args_list if c[0]]
    for txt in all_texts:
        assert "муте" not in txt.lower(), f"/pay leaked shadow mute: {txt}"
