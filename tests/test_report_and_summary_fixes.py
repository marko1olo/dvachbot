# -*- coding: utf-8 -*-
"""Regression tests for Worker 1 main.py fixes:
1. cmd_report on relayed human posts (reported_msg.from_user.is_bot=True) vs bot/AI/system posts.
2. cmd_start accepts both 'token' and 'token_request'.
3. System summary headers pass is_system=True in cmd_summarize and periodic_board_summary.
4. _format_in_chat_chronicle max_body_utf16 raised from 2400 to 3650 (outer max_utf16=4000).
5. _get_summarize_prompt_and_chunk keeps raw /b/ prompts primary without lens overrides.
6. _strip_hallucinated_post_refs leaves no stray <> or &lt;&gt; outside code/pre blocks.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import inspect
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main
from summarize import sanitize_summary_html

UTC = timezone.utc


def _make_relayed_msg(
    *,
    bot_id: int = 555000,
    chat_id: int = 1001,
    message_id: int = 50,
    text: str = "Пост №635001\nОбычный пост человека",
    is_bot: bool = True,
) -> MagicMock:
    msg = MagicMock()
    msg.chat = SimpleNamespace(id=chat_id, type="private")
    msg.message_id = message_id
    msg.text = text
    msg.caption = None
    msg.from_user = SimpleNamespace(id=bot_id, is_bot=is_bot, username="dvach_chatbot")
    return msg


def _make_cmd_msg(
    *,
    user_id: int = 777123,
    bot_id: int = 555000,
    chat_id: int = 1001,
    message_id: int = 51,
    text: str = "/report спам",
    reply_to_message: MagicMock | None = None,
    chat_type: str = "private",
) -> MagicMock:
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=user_id, is_bot=False, first_name="Anon")
    msg.chat = SimpleNamespace(id=chat_id, type=chat_type)
    msg.message_id = message_id
    msg.text = text
    msg.caption = None
    msg.reply_to_message = reply_to_message
    msg.bot = AsyncMock()
    msg.bot.id = bot_id
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()
    return msg


def _close_spawned_coros(spawn_mock: MagicMock) -> list[str]:
    names = []
    for call in spawn_mock.call_args_list:
        coro = call.args[0]
        names.append(getattr(coro, "__name__", repr(coro)))
        if asyncio.iscoroutine(coro):
            coro.close()
    return names


@pytest.fixture(autouse=True)
def _reset_local_state():
    orig_cooldowns = dict(main._REPORT_USER_COOLDOWNS)
    orig_cache = dict(main._SUMMARY_CACHE)
    orig_peak = dict(main._LAST_DRAMA_PEAK_META)
    main._REPORT_USER_COOLDOWNS.clear()
    main._SUMMARY_CACHE.clear()
    main._LAST_DRAMA_PEAK_META.clear()
    try:
        yield
    finally:
        main._REPORT_USER_COOLDOWNS.clear()
        main._REPORT_USER_COOLDOWNS.update(orig_cooldowns)
        main._SUMMARY_CACHE.clear()
        main._SUMMARY_CACHE.update(orig_cache)
        main._LAST_DRAMA_PEAK_META.clear()
        main._LAST_DRAMA_PEAK_META.update(orig_peak)


# =============================================================================
# 1. cmd_report: relayed human posts vs bot/system/AI posts
# =============================================================================


@pytest.mark.asyncio
async def test_cmd_report_relayed_human_post_not_blocked_as_bot():
    relayed = _make_relayed_msg(bot_id=555000, text="Пост №635001\nРеальный текст анона")
    cmd_msg = _make_cmd_msg(user_id=777123, bot_id=555000, text="/report спам", reply_to_message=relayed)

    p_data = {
        "post_num": 635001,
        "author_id": 123456,
        "board_id": "b",
        "content": {"type": "text", "text": "Реальный текст анона"},
    }
    mock_cursor = AsyncMock()
    mock_cursor.fetchone.return_value = None
    mock_cursor.__aenter__.return_value = mock_cursor
    mock_db = MagicMock()
    mock_db.execute.return_value = mock_cursor

    with patch("main.get_post_by_num", new=AsyncMock(return_value=p_data)), \
         patch("main.get_pool", new=AsyncMock(return_value=mock_db)), \
         patch("main.spawn_task") as mock_spawn:
        await main.cmd_report(cmd_msg, board_id="b", stream="ru")

    coro_names = _close_spawned_coros(mock_spawn)
    assert "process_report_pipeline" in coro_names
    assert 777123 in main._REPORT_USER_COOLDOWNS
    for call in cmd_msg.answer.call_args_list:
        assert "Жалоба на бота" not in call.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "p_data",
    [
        {"post_num": 635010, "author_id": 0, "board_id": "b", "content": {"type": "text", "text": "sys"}},
        {"post_num": 635011, "author_id": 555000, "board_id": "b", "content": {"type": "text", "text": "bot"}},
        {"post_num": 635012, "author_id": 111, "board_id": "b", "is_bot": True, "content": {"type": "text"}},
        {"post_num": 635013, "author_id": 111, "board_id": "b", "is_system_message": True, "content": {"type": "text"}},
        {"post_num": 635014, "author_id": 111, "board_id": "b", "is_ai": True, "content": {"type": "text"}},
        {"post_num": 635015, "author_id": 111, "board_id": "b", "is_ai_roast": True, "content": {"type": "text"}},
        {"post_num": 635016, "author_id": 111, "board_id": "b", "is_cyberchad": True, "content": {"type": "text"}},
        {"post_num": 635017, "author_id": 111, "board_id": "b", "is_anchor": True, "content": {"type": "text"}},
        {"post_num": 635018, "author_id": 111, "board_id": "b", "content": {"type": "text", "is_bot": True}},
        {"post_num": 635019, "author_id": 111, "board_id": "b", "content": {"type": "text", "is_system_message": True}},
        {"post_num": 635020, "author_id": 111, "board_id": "b", "content": {"type": "text", "is_ai": True}},
        {"post_num": 635021, "author_id": 111, "board_id": "b", "content": {"type": "text", "is_ai_roast": True}},
        {"post_num": 635022, "author_id": 111, "board_id": "b", "content": {"type": "text", "is_cyberchad": True}},
        {"post_num": 635023, "author_id": 111, "board_id": "b", "content": {"type": "text", "is_anchor": True}},
    ],
)
async def test_cmd_report_blocks_bot_system_and_ai_posts(p_data):
    pnum = p_data["post_num"]
    relayed = _make_relayed_msg(bot_id=555000, text=f"Пост №{pnum}\nТекст")
    cmd_msg = _make_cmd_msg(user_id=777123, bot_id=555000, text="/report", reply_to_message=relayed)

    with patch("main.get_post_by_num", new=AsyncMock(return_value=p_data)), \
         patch("main.spawn_task") as mock_spawn:
        await main.cmd_report(cmd_msg, board_id="b", stream="ru")

    coro_names = _close_spawned_coros(mock_spawn)
    assert "process_report_pipeline" not in coro_names
    assert cmd_msg.answer.called
    assert "Жалоба на бота" in cmd_msg.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_cmd_report_without_post_num_respects_resolved_human_and_bot_fallback():
    relayed = _make_relayed_msg(bot_id=555000, text="Без номера поста")
    cmd_msg = _make_cmd_msg(user_id=777123, bot_id=555000, text="/report спам", reply_to_message=relayed)

    # Case 1: no post_num and author_id==0 -> fallback to reported_from_user.is_bot
    with patch("main.get_post_info_by_copy", new=AsyncMock(return_value=None)), \
         patch("main.get_author_id_by_reply", new=AsyncMock(return_value=0)), \
         patch("main.spawn_task") as mock_spawn:
        await main.cmd_report(cmd_msg, board_id="b", stream="ru")
    _close_spawned_coros(mock_spawn)
    assert "Жалоба на бота" in cmd_msg.answer.call_args.args[0]

    # Case 2: no post_num but author_id resolved to real human -> NOT blocked as bot
    cmd_msg2 = _make_cmd_msg(user_id=777124, bot_id=555000, text="/report спам", reply_to_message=relayed)
    with patch("main.get_post_info_by_copy", new=AsyncMock(return_value=None)), \
         patch("main.get_author_id_by_reply", new=AsyncMock(return_value=424242)), \
         patch("main.spawn_task") as mock_spawn2:
        await main.cmd_report(cmd_msg2, board_id="b", stream="ru")
    coro_names = _close_spawned_coros(mock_spawn2)
    assert "process_report_pipeline" in coro_names
    for call in cmd_msg2.answer.call_args_list:
        assert "Жалоба на бота" not in call.args[0]


@pytest.mark.asyncio
async def test_cmd_report_with_isolated_test_db_end_to_end(isolated_test_db):
    db = isolated_test_db
    await db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')"
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, 'b', ?, ?, ?)",
        (635901, 424242, json.dumps({"type": "text", "text": "human post"}), time.time()),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, 'b', ?, ?, ?)",
        (635902, 0, json.dumps({"type": "text", "text": "summary", "is_system_message": True}), time.time()),
    )
    await db.commit()

    human_relayed = _make_relayed_msg(bot_id=555000, text="Пост №635901\nhuman post")
    human_cmd = _make_cmd_msg(user_id=888111, bot_id=555000, text="/report спам", reply_to_message=human_relayed)
    sys_relayed = _make_relayed_msg(bot_id=555000, text="Пост №635902\nsummary")
    sys_cmd = _make_cmd_msg(user_id=888222, bot_id=555000, text="/report спам", reply_to_message=sys_relayed)

    with patch("main.get_pool", new=AsyncMock(return_value=db)), \
         patch("common.db_pool.get_pool", new=AsyncMock(return_value=db)), \
         patch("main.spawn_task") as mock_spawn:
        await main.cmd_report(human_cmd, board_id="b", stream="ru")
        human_coros = _close_spawned_coros(mock_spawn)
        mock_spawn.reset_mock()

        await main.cmd_report(sys_cmd, board_id="b", stream="ru")
        sys_coros = _close_spawned_coros(mock_spawn)

    assert "process_report_pipeline" in human_coros
    assert "process_report_pipeline" not in sys_coros
    assert "Жалоба на бота" in sys_cmd.answer.call_args.args[0]


# =============================================================================
# 2. cmd_start: accepts both 'token' and 'token_request'
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/start token", "/start token_request", "/start TOKEN_REQUEST"])
async def test_cmd_start_accepts_token_and_token_request(text):
    msg = _make_cmd_msg(text=text)
    state = AsyncMock()
    with patch("main.cmd_token", new=AsyncMock()) as mock_cmd_token:
        await main.cmd_start(msg, state=state, board_id="b", stream="ru")
    mock_cmd_token.assert_awaited_once_with(msg, "b", stream="ru")


@pytest.mark.asyncio
async def test_cmd_start_ignores_other_payload_for_token():
    msg = _make_cmd_msg(text="/start welcome")
    state = AsyncMock()
    with patch("main.cmd_token", new=AsyncMock()) as mock_cmd_token, \
         patch("main.THREAD_BOARDS", set()), \
         patch("main.board_data", {"b": {"users": {"active": set(), "banned": set()}, "user_state": {}}}), \
         patch("main.add_or_activate_user", new=AsyncMock()) as mock_activate, \
         patch("main.send_welcome_sequence", new=AsyncMock(return_value=True)), \
         patch("main.spawn_task") as mock_spawn:
        await main.cmd_start(msg, state=state, board_id="b", stream="ru")
    _close_spawned_coros(mock_spawn)
    mock_cmd_token.assert_not_awaited()
    mock_activate.assert_awaited_once()


# =============================================================================
# 3 & 4. System summary headers (is_system=True) & chronicle truncation (3650)
# =============================================================================


def test_format_in_chat_chronicle_raises_body_limit_to_3650():
    sig = inspect.signature(main._format_in_chat_chronicle)
    assert sig.parameters["max_body_utf16"].default == 3650

    tail_marker = "⚖️ Сухой вердикт: финал не обрезан"
    body = "<b>Итоги</b>\n" + ("А" * 2700) + "\n" + tail_marker
    out = main._format_in_chat_chronicle("☕️ <b>Саммари борды /b/</b>", body)
    assert tail_marker in out
    assert "<blockquote expandable>" in out
    assert len(out.encode("utf-16-le")) // 2 <= 4000

    huge_body = "<b>Лонг</b>\n" + ("Б" * 4500)
    out_huge = main._format_in_chat_chronicle("☕️ <b>Саммари борды /b/</b>", huge_body)
    assert len(out_huge.encode("utf-16-le")) // 2 <= 4000
    assert "</blockquote>" in out_huge


@pytest.mark.asyncio
async def test_cmd_summarize_uses_is_system_header_and_3650_body_limit():
    tail_marker = "⚖️ Сухой вердикт: полный финал"
    long_body = "<b>Разбор замеса</b>\n" + ("Текст хроники #635043. " * 120) + "\n" + tail_marker
    assert len(long_body) > 2500

    b_state = {"last_summarize_time": 0, "users": {"active": {10}, "banned": set()}}
    msg = _make_cmd_msg(user_id=10, chat_id=-1001, text="/sum")
    enqueued = []

    async def _fake_enqueue(bid, payload):
        enqueued.append((bid, payload))

    mock_format_header = AsyncMock(return_value="Пост №7773")
    with patch.object(main, "board_data", {"b": b_state}), \
         patch.object(main, "THREAD_BOARDS", set()), \
         patch.object(main, "BOARD_CONFIG", {"b": {"name": "/b/"}}), \
         patch.object(main, "is_admin", return_value=True), \
         patch.object(main, "_get_summarize_prompt_and_chunk", new=AsyncMock(return_value=("p", "info", "#635043 Анон: тест " * 15, False, False))), \
         patch.object(main, "summarize_text_with_hf", new=AsyncMock(return_value=long_body)), \
         patch.object(main, "create_telegraph_page_async", new=AsyncMock(return_value="https://telegra.ph/s-1")), \
         patch.object(main, "create_post", new=AsyncMock(return_value=7773)), \
         patch.object(main, "format_header", new=mock_format_header), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", side_effect=_fake_enqueue):
        await main.cmd_summarize(msg, board_id="b", stream="ru")

    mock_format_header.assert_awaited_once_with("b", 7773, is_system=True)
    assert len(enqueued) == 1
    post_text = enqueued[0][1]["content"]["text"]
    assert tail_marker in post_text


@pytest.mark.asyncio
async def test_periodic_board_summary_uses_is_system_header_and_3650_body_limit(tmp_path):
    state_file = str(tmp_path / "auto_summary_state.json")
    now_day = (datetime(2026, 12, 25, 23, 0, tzinfo=UTC) - timedelta(hours=3)).timestamp()
    main._LAST_DRAMA_PEAK_META["b"] = {"peak_label": "21:10–22:30"}

    tail_marker = "⚖️ Сухой вердикт: пиковый финал"
    long_body = "<b>Главный замес</b>\n" + ("Спорили про #635322. " * 130) + "\n" + tail_marker
    assert len(long_body) > 2500

    enqueued = []

    async def _fake_enqueue(bid, payload):
        enqueued.append((bid, payload))

    mock_format_header = AsyncMock(return_value="Пост №8889")
    with patch.object(main, "_AUTO_SUMMARY_STATE_FILE", state_file), \
         patch.object(main, "board_data", {"b": {"users": {"active": {1, 2}, "banned": set()}}}), \
         patch.object(main, "THREAD_BOARDS", set()), \
         patch.object(main, "_get_eligible_auto_summary_boards", new=AsyncMock(return_value=["b"])), \
         patch.object(main, "_get_last_auto_summary_time", return_value=0.0), \
         patch.object(main, "_check_board_inactivity_for_auto_summary", new=AsyncMock(return_value=(True, "drama_peak_cooled"))), \
         patch.object(main, "_get_summarize_prompt_and_chunk", new=AsyncMock(return_value=("prompt", "info", "#635322 Анон: спор " * 20, False, False))), \
         patch.object(main, "summarize_text_with_hf", new=AsyncMock(return_value=long_body)), \
         patch.object(main, "create_telegraph_page_async", new=AsyncMock(return_value="https://telegra.ph/peak-2")), \
         patch.object(main, "create_post", new=AsyncMock(return_value=8889)), \
         patch.object(main, "format_header", new=mock_format_header), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", side_effect=_fake_enqueue), \
         patch("banner_manager.get_banner_delivery_payload", return_value=("", None, None)), \
         patch("time.time", return_value=now_day), \
         patch("asyncio.sleep", side_effect=[None, asyncio.CancelledError]):
        with pytest.raises(asyncio.CancelledError):
            await main.periodic_board_summary()

    mock_format_header.assert_awaited_once_with("b", 8889, is_system=True)
    assert len(enqueued) == 1
    post_text = enqueued[0][1]["content"]["text"]
    assert tail_marker in post_text


# =============================================================================
# 5. _get_summarize_prompt_and_chunk: raw /b/ prompts primary, no lens override
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "paragraph_count,pool_attr",
    [
        (2, "SUMMARIZE_PROMPTS_BOARD_SHORT"),
        (4, "SUMMARIZE_PROMPTS_BOARD"),
        (8, "SUMMARIZE_PROMPTS_BOARD_LONG"),
    ],
)
async def test_board_summarize_prompt_is_raw_primary_without_lens(paragraph_count, pool_attr):
    pool = getattr(main, pool_attr)
    with patch.object(main, "get_board_chunk", new=AsyncMock(return_value="chunk")), \
         patch("summarize.pick_summary_lens", side_effect=AssertionError("lens must not be called")):
        prompt, info_text, chunk, is_blat, is_warhammer = await main._get_summarize_prompt_and_chunk(
            board_id="b",
            thread_id=None,
            thread_info={},
            lang="ru",
            paragraph_count=paragraph_count,
            is_blat=False,
            is_warhammer=False,
        )

    assert chunk == "chunk"
    assert info_text == "За последние 6 часов на доске /b/"
    assert is_blat is False and is_warhammer is False
    assert "ДОП. ОРИЕНТИР ФОРМАТА" not in prompt
    assert "ЛИНЗА РАЗБОРА" not in prompt
    assert any(prompt.startswith(candidate[:80]) for candidate in pool)


@pytest.mark.asyncio
async def test_thread_summarize_prompt_has_no_lens_override():
    with patch.object(main, "get_board_chunk", new=AsyncMock(return_value="thread chunk")), \
         patch("summarize.pick_summary_lens", side_effect=AssertionError("lens must not be called")):
        prompt, info_text, _chunk, is_blat, is_warhammer = await main._get_summarize_prompt_and_chunk(
            board_id="thread",
            thread_id="t_123",
            thread_info={"title": "Тестовый тред"},
            lang="ru",
            paragraph_count=3,
            is_blat=False,
            is_warhammer=False,
        )

    assert info_text == "За последние 6 часов в треде"
    assert is_blat is False and is_warhammer is False
    assert "ЛИНЗА РАЗБОРА" not in prompt
    assert "Тестовый тред" in prompt


# =============================================================================
# 6. _strip_hallucinated_post_refs: no stray <> or &lt;&gt;
# =============================================================================


@pytest.mark.parametrize(
    "raw,valid_nums,expected_absent",
    [
        ("Финальный раунд: <>>999999> с объявлением изоляции", {635322}, ("<>", "&lt;&gt;", "999999")),
        ("Финальный раунд: <&gt;&gt;999999> с объявлением изоляции", {635322}, ("<>", "&lt;&gt;", "999999")),
        ("Финальный раунд: &lt;&gt;&gt;999999&gt; с объявлением изоляции", {635322}, ("<>", "&lt;&gt;", "999999")),
        ("Финальный раунд: < >>999999 > с объявлением изоляции", {635322}, ("<>", "< >", "&lt;&gt;", "999999")),
        ("Финальный раунд: <> с объявлением изоляции", {635322}, ("<>", "&lt;&gt;")),
        ("Финальный раунд: &lt;&gt; с объявлением изоляции", {635322}, ("<>", "&lt;&gt;")),
        ("Финальный раунд: <<>> с объявлением изоляции", {635322}, ("<<>>", "<>", "&lt;&gt;")),
        ("Финальный раунд: (<>>999999>) с объявлением изоляции", {635322}, ("<>", "()", "&lt;&gt;", "999999")),
        ("Финальный раунд: <> с объявлением изоляции", set(), ("<>", "&lt;&gt;")),
    ],
)
def test_strip_hallucinated_post_refs_cleans_empty_angle_brackets(raw, valid_nums, expected_absent):
    cleaned = main._strip_hallucinated_post_refs(raw, valid_nums)
    sanitized = sanitize_summary_html(cleaned)
    assert "Финальный раунд: с объявлением изоляции" in sanitized
    for bad in expected_absent:
        assert bad not in cleaned
        assert bad not in sanitized


def test_strip_hallucinated_post_refs_preserves_valid_refs_and_code_blocks():
    raw = (
        'Валид >>631204 и <>>631204>, ссылка <a href="https://tgach.top/p/631190">>>631190</a>, '
        'код <code>x <> y</code> и <pre>a &lt;&gt; b</pre>, фейк <>>999999>.'
    )
    cleaned = main._strip_hallucinated_post_refs(raw, {631204, 631190})
    assert ">>631204" in cleaned
    assert '<a href="https://tgach.top/p/631190">>>631190</a>' in cleaned
    assert "<code>x <> y</code>" in cleaned
    assert "<pre>a &lt;&gt; b</pre>" in cleaned
    assert "999999" not in cleaned
